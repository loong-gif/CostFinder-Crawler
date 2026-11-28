import pytest

from monitor_price_plan_support import RAW, SOURCE, _evidence, _graph, _offer, _operation, _with_extra_offer
from utils.monitor_price_plan import build_plan
from utils.monitor_price_plan_offer import _offer_block
from utils.offer_fingerprint import normalize_offer_raw_text


FILLER_OFFER = "Receive $150 off on select fillers*"
HUB_CHILD = {**SOURCE, "url": "https://clinic.example/specials/botox"}


def _filler_offer():
    return _offer(offer_raw_text=FILLER_OFFER, regular_price=None, discount_price=None, discount_amount=150,
                  is_new_customer_required=True, items=[{"item_name": "Fillers", "delivered_units": None}])


def _no_rows_graph():
    graph = _graph()
    graph.update(promotions=[], offers=[], items=[], services=[])
    return graph


def _repriced_offer():
    return _offer(offer_raw_text=RAW.replace("$350", "$400"), discount_price=400)


def test_database_rejected_offer_is_left_out_and_nothing_is_removed():
    dysport = _offer(offer_raw_text="Dysport Regular $300 Special $200", regular_price=300, discount_price=200,
                     items=[{"item_name": "Dysport", "service_id": 13}])
    rejected = [{"scope": "offer", "offer_key": normalize_offer_raw_text(dysport["offer_raw_text"]), "offer_id": None}]
    plan = build_plan(SOURCE, _with_extra_offer(_graph()), _evidence([_repriced_offer(), dysport]), {},
                      rejected=rejected)
    assert plan["status"] == "ready", plan
    assert plan["review"] == [{"reason": "database_rejected", "offer_index": 1, "blocking": False}]
    assert _operation(plan, "promo_offer_master", 4)["values"]["discount_price"] == 400
    assert [op["id"] for op in plan["operations"] if op["table"] == "promo_offer_master"] == [4]
    assert _operation(plan, "clinic_promotions", 3)["values"]["promotion_content"] == [
        _repriced_offer()["offer_raw_text"]]


@pytest.mark.parametrize("offer_id,item_id", [(4, 5), (6, 8)])
def test_database_rejected_offer_id_gets_no_operation_for_the_offer_or_its_item(offer_id, item_id):
    # offer 4 本应更新价格，offer 6 本应因页面上已没有而停用
    rejected = [{"scope": "offer", "offer_key": None, "offer_id": offer_id}]
    plan = build_plan(SOURCE, _with_extra_offer(_graph()), _evidence([_repriced_offer()]), {}, rejected=rejected)
    assert plan["status"] == "ready", plan
    touched = {(op["table"], op["id"]) for op in plan["operations"]}
    assert not touched & {("promo_offer_master", offer_id), ("promo_offer_items", item_id)}
    assert ("promo_offer_master", 10 - offer_id) in touched


def _extraction_rejection(business_id=7):
    return {"scope": "offer", "business_id": business_id, "offer_key": normalize_offer_raw_text(RAW), "offer_id": 4,
            "guard": "batch_gate_failed", "error": "P0001: batch_gate_failed: G_units_in_text_not_delivered",
            "reextract_attempts": 1}


def _correction(business_id=7):
    from utils.monitor_offer_reextract import CORRECTION_KEY
    return {**_repriced_offer(), CORRECTION_KEY: {"identities": [
        {"business_id": business_id, "offer_key": normalize_offer_raw_text(RAW), "offer_id": 4}]}}


def test_accepted_correction_alone_passes_the_rejection_it_corrected():
    rejected = [_extraction_rejection()]
    # 没有改正身份的同一 offer 仍被排除；带有本商家改正身份的那一条写入已有 offer 4
    plain = build_plan(SOURCE, _graph(), _evidence([_repriced_offer()]), {}, rejected=rejected)
    assert not any(op["table"] == "promo_offer_master" and op["id"] == 4 for op in plain["operations"])
    plan = build_plan(SOURCE, _graph(), _evidence([_correction()]), {}, rejected=rejected)
    assert plan["status"] == "ready", plan
    assert _operation(plan, "promo_offer_master", 4)["values"]["discount_price"] == 400


def test_correction_of_another_branch_or_ambiguous_correction_stays_excluded():
    rejected = [_extraction_rejection()]
    other = build_plan(SOURCE, _graph(), _evidence([_correction(business_id=8)]), {}, rejected=rejected)
    assert not any(op["table"] == "promo_offer_master" and op["id"] == 4 for op in other["operations"])
    # 两条 offer 都声称改正同一条记录：不猜，哪条都不放行
    twice = build_plan(SOURCE, _graph(), _evidence([_correction(), _correction()]), {}, rejected=rejected)
    assert not any(op["table"] == "promo_offer_master" and op["id"] == 4 for op in twice["operations"])
    # 不是抽取类的拒绝（没有报错原文）不能被改正越过
    content = [{"scope": "offer", "business_id": 7, "offer_key": None, "offer_id": 4}]
    plan = build_plan(SOURCE, _graph(), _evidence([_correction()]), {}, rejected=content)
    assert not any(op["table"] == "promo_offer_master" and op["id"] == 4 for op in plan["operations"])


def test_database_rejected_promotion_only_reactivates_the_existing_row():
    rejected = [{"scope": "promotion", "offer_key": None, "offer_id": None}]
    graph = _graph()
    graph["promotions"][0]["is_active"] = False
    evidence = _evidence([_repriced_offer()])
    plan = build_plan(SOURCE, graph, evidence, {}, rejected=rejected)
    assert _operation(plan, "clinic_promotions", 3)["values"] == {"is_active": True}
    assert _operation(plan, "promo_offer_master", 4)["values"]["discount_price"] == 400
    new = build_plan(SOURCE, _no_rows_graph(), evidence, {}, rejected=rejected)
    assert new["status"] == "review" and new["operations"] == []
    assert new["review"][-1]["reason"] == "database_rejected"


def test_hub_child_page_inserts_nothing_and_only_updates_offers_of_the_existing_row():
    evidence = _evidence([_repriced_offer()], url=HUB_CHILD["url"])
    new = build_plan(HUB_CHILD, _no_rows_graph(), evidence, {})
    assert new["status"] == "review" and new["operations"] == []
    assert new["review"][-1]["reason"] == "hub_child_url"
    graph = _graph()
    graph["promotions"][0]["source_url"] = HUB_CHILD["url"]
    plan = build_plan(HUB_CHILD, graph, evidence, {})
    assert plan["status"] == "ready" and plan["review"] == [], plan
    assert {op["table"] for op in plan["operations"]} == {"promo_offer_master", "promo_offer_items"}


def test_new_customer_footnote_in_the_offer_block_is_kept():
    markdown = ("## Filler Specials\n\n" + FILLER_OFFER + "\n\n"
                "*Valid for new patients only. Cannot be combined with any other offers.\n\n"
                "## Botox\n\nBotox 50 units Regular $450 Special $350")
    plan = build_plan(SOURCE, _no_rows_graph(), _evidence([_filler_offer()], markdown=markdown), {})
    assert plan["status"] == "ready" and plan["review"] == [], plan
    assert _operation(plan, "promo_offer_master", -1)["values"]["is_new_customer_required"] is True


def test_new_customer_text_under_another_heading_does_not_support_the_flag():
    # 新客字样只限定另一个标题下的 Botox：不证明 filler offer 的标志，页面整体也不要求新客，标志清除
    markdown = ("## Filler Specials\n\n" + FILLER_OFFER + "\n\n"
                "## Botox\n\nNew patients only. Valid for the first appointment.")
    plan = build_plan(SOURCE, _no_rows_graph(), _evidence([_filler_offer()], markdown=markdown), {})
    assert plan["status"] == "ready", plan
    assert _operation(plan, "promo_offer_master", -1)["values"]["is_new_customer_required"] is False


def test_offer_block_uses_the_card_that_matches_the_whole_quote():
    # 两张卡片都以 "Botox" 开头：按完整原文定位第二张卡片，第一张卡片的新客脚注不算它的条件
    markdown = ("## Botox\n\nBotox\n$10/unit for new patients\n\n*New patients only.\n\n"
                "## Members\n\nBotox\n$9/unit for members")
    block = _offer_block("Botox\n$9/unit for members", markdown)
    assert block is not None and "$9/unit for members" in block and "New patients only" not in block
    assert _offer_block("Botox", markdown) is None


def test_page_heading_above_the_offer_heading_supports_the_new_customer_flag():
    # radiancemedspalouisville.com：页面标题 "New Patient Specials" 限定其下各子标题的卡片
    markdown = "# New Patient Specials\n\n## Fillers\n\n" + FILLER_OFFER
    plan = build_plan(SOURCE, _no_rows_graph(), _evidence([_filler_offer()], markdown=markdown), {})
    assert plan["status"] == "ready", plan
    assert _operation(plan, "promo_offer_master", -1)["values"]["is_new_customer_required"] is True


def test_partial_extraction_retains_unprocessed_promotion_content():
    graph = _graph()
    graph["promotions"][0]["promotion_content"].append("Unprocessed image-only facial offer")
    offer = _offer(offer_raw_text="Botox 50 units Regular $450 Special $400", discount_price=400)
    plan = build_plan(SOURCE, graph, _evidence([offer], complete=False), {})
    content = _operation(plan, "clinic_promotions", 3)["values"]["promotion_content"]
    assert content == [offer["offer_raw_text"], "Unprocessed image-only facial offer"]


def test_nonpackage_total_without_delivered_quantity_uses_trigger_coalesce_one():
    offer = _offer(offer_raw_text="Botox Regular $450 Special $350",
                   items=[{"item_name": "Botox", "service_id": 12}])
    plan = build_plan(SOURCE, _graph(), _evidence([offer]), {})
    assert plan["status"] == "ready", plan
    values = _operation(plan, "promo_offer_items", 5)["values"]
    assert values["delivered_units"] is None and values["unit_price"] == 350


def test_duplicate_new_evidence_offer_is_not_inserted_twice():
    graph = _graph()
    graph.update(promotions=[], offers=[], items=[])
    plan = build_plan(SOURCE, graph, _evidence([_offer(), _offer()], promotion_end_date="2026-10-31"), {})
    assert plan["status"] == "ready" and plan["review"] == []
    assert sum(op["table"] == "promo_offer_master" for op in plan["operations"]) == 1


def test_http_www_alias_preserves_existing_source_url_on_update():
    graph = _graph()
    graph["promotions"][0]["source_url"] = "http://www.clinic.example/specials/"
    offer = _offer(offer_raw_text=RAW.replace("$350", "$400"), discount_price=400)
    plan = build_plan(SOURCE, graph, _evidence([offer], url="https://www.clinic.example/specials"), {})
    assert plan["status"] == "ready", plan
    assert "source_url" not in _operation(plan, "clinic_promotions", 3)["values"]


def test_promotion_content_is_validated_quote_array_not_full_page_markdown():
    offer = _offer(offer_raw_text=RAW.replace("$350", "$400"), discount_price=400)
    markdown = "Hidden old regular service menu $999\n" + offer["offer_raw_text"] + "\nContact us"
    plan = build_plan(SOURCE, _graph(), _evidence([offer], markdown=markdown), {})
    assert plan["status"] == "ready"
    assert _operation(plan, "clinic_promotions", 3)["values"]["promotion_content"] == [offer["offer_raw_text"]]


def test_multiple_validated_offers_persist_all_quotes_in_same_campaign():
    graph = _with_extra_offer(_graph())
    dysport = _offer(offer_raw_text="Dysport Regular $300 Special $200", regular_price=300, discount_price=200,
                     items=[{"item_name": "Dysport", "service_id": 13}])
    plan = build_plan(SOURCE, graph, _evidence([_offer(), dysport]), {})
    assert plan["status"] == "ready", plan
    assert _operation(plan, "clinic_promotions", 3)["values"]["promotion_content"] == [RAW, dysport["offer_raw_text"]]


def test_verified_complete_ocr_offer_may_update_prices():
    offer = _offer(offer_raw_text=RAW.replace("$350", "$400"), discount_price=400, visibility="image_only")
    plan = build_plan(SOURCE, _graph(), _evidence([offer], image_review_complete=True), {})
    assert plan["status"] == "ready", plan
    assert plan["evidence_summary"]["complete"] is True
    assert _operation(plan, "promo_offer_master", 4)["values"]["discount_price"] == 400


def test_blanket_scope_change_is_a_new_offer_not_price_only_rewrite():
    graph = _graph()
    graph["offers"][0].update(offer_raw_text="Special 20% off all services", regular_price=None,
                              discount_price=None, discount_percent=20)
    graph["items"][0].update(service_id=None, item_name="All services", delivered_units=None, unit_price=None)
    offer = _offer(offer_raw_text="Special 20% off all products", regular_price=None, discount_price=None,
                   discount_percent=20, items=[{"item_name": "All products"}])
    plan = build_plan(SOURCE, graph, _evidence([offer]), {})
    assert plan["status"] == "ready", plan
    assert any(op["table"] == "promo_offer_master" and op["action"] == "insert" for op in plan["operations"])
    assert _operation(plan, "promo_offer_master", 4)["values"] == {"is_active": False}
    assert all("is_offer_extracted" not in op["values"] for op in plan["operations"]
               if op["table"] == "clinic_promotions")


def test_others_placeholder_resolves_exact_non_injectable_service():
    graph = _graph()
    graph["services"][0]["service_name"] = "Hydrafacial"
    offer = _offer(offer_raw_text="Hydrafacial Regular $450 Special $350",
                   items=[{"service_name":"Others","item_name":"Hydrafacial","quantity":None,"unit_price":None}])
    plan = build_plan(SOURCE,graph,_evidence([offer]),{})
    assert plan["status"] == "ready", plan
    changes = _operation(plan,"promo_offer_items",5)["values"]
    assert changes.get("service_id",graph["items"][0]["service_id"]) == 12


def test_percent_only_per_unit_offer_preserves_explicit_source_rate():
    offer = _offer(offer_raw_text="Botox Special $8.99/unit, 20% off", regular_price=None,discount_price=None,
        discount_percent=20,price_model="per_unit",quantity_kind="variable",
        items=[{"item_name":"Botox","service_id":12,"delivered_units":None,"unit_price":8.99,"unit_type":"unit"}])
    plan = build_plan(SOURCE,_graph(),_evidence([offer]),{})
    assert plan["status"] == "ready",plan
    assert _operation(plan,"promo_offer_master",4)["values"]["discount_price"] is None
    assert _operation(plan,"promo_offer_items",5)["values"]["unit_price"] == 8.99


@pytest.mark.parametrize("quantity",[1.5,32768])
def test_unrepresentable_fixed_quantity_requires_review(quantity):
    offer=_offer(items=[{"item_name":"Botox","service_id":12,"delivered_units":quantity}])
    plan=build_plan(SOURCE,_graph(),_evidence([offer]),{})
    assert plan["status"] == "review" and not plan["operations"]


def test_legacy_null_conditions_match_empty_current_conditions_preserving_id():
    graph=_graph();graph["offers"][0]["conditions"]=None
    offer=_offer(offer_raw_text=RAW.replace("$350","$400"),discount_price=400)
    plan=build_plan(SOURCE,graph,_evidence([offer]),{})
    assert plan["status"] == "ready",plan
    assert all(op["action"] == "update" for op in plan["operations"])
    assert _operation(plan,"promo_offer_master",4)["values"]["discount_price"] == 400


def test_empty_page_without_live_rows_is_a_noop_not_review():
    graph = _graph()
    graph["promotions"][0]["is_active"] = False
    graph["offers"][0]["is_active"] = False
    evidence = _evidence([], complete=False, markdown="Botox treatment information")
    plan = build_plan(SOURCE, graph, evidence, {})
    assert plan["status"] == "ready" and plan["operations"] == [], plan
    assert plan["notes"][-1]["reason"] == "no_offers_and_no_live_rows"


def test_empty_page_with_live_rows_still_requires_review():
    evidence = _evidence([], complete=False, markdown="Botox treatment information")
    plan = build_plan(SOURCE, _graph(), evidence, {})
    assert plan["status"] == "review"
    assert plan["review"][-1]["reason"] == "inaccessible_empty_or_unresolved_evidence"


def test_unsupported_item_quantity_is_written_as_null_not_reviewed():
    raw = "Botox Regular $450 Special $350"
    offer = _offer(offer_raw_text=raw, items=[{"item_name": "Botox", "service_id": 12, "delivered_units": 50}])
    graph = _graph()
    graph["offers"][0]["offer_raw_text"] = raw
    plan = build_plan(SOURCE, graph, _evidence([offer]), {})
    assert plan["status"] == "ready", plan
    assert not any(r["reason"] == "unsupported_scope_or_quantity" for r in plan["review"])
    assert _operation(plan, "promo_offer_items", 5)["values"]["delivered_units"] is None


def test_unsupported_new_customer_flag_is_cleared_only_when_page_is_silent():
    offer = _offer(is_new_customer_required=True)
    silent = build_plan(SOURCE, _graph(), _evidence([offer]), {})
    assert silent["status"] == "ready" and silent["operations"] == [], silent
    # 新客字样在 offer 区块之外（另一段）、页面整体写了新客限制：不能证明标志，也不能悄悄清除
    mentioned = build_plan(SOURCE, _graph(), _evidence([offer], markdown=RAW + "\n\nNew patient special"), {})
    assert any(r["reason"] == "unsupported_scope_or_quantity" for r in mentioned["review"]), mentioned


def test_variant_reconciliation_mismatch_blocks_write():
    variant = _offer(
        offer_raw_text="Naked TOX\nMember\n10 Units TOX Package\n$69.90",
        discount_price=69.9,
        regular_price=79.9,
        is_membership_required=True,
        conditions=["Member", "10 Units TOX Package"],
        items=[{"item_name": "Naked TOX", "service_id": 12, "delivered_units": 10, "unit_price": None}],
        purchase_variant=True,
    )
    evidence = _evidence([variant], product_variant_reconciliation=[{
        "variant_expected": 2, "variant_skipped": [], "variant_capture_count": 1}])
    plan = build_plan(SOURCE, _graph(), evidence, {})
    assert any(r["reason"] == "variant_reconciliation_mismatch" for r in plan["review"]), plan


def test_variant_units_one_triggers_reconciliation_review():
    variant = _offer(
        offer_raw_text="Naked TOX\nMember\n10 Units TOX Package\n$69.90",
        discount_price=69.9,
        is_membership_required=True,
        conditions=["Member", "10 Units TOX Package"],
        items=[{"item_name": "Naked TOX", "service_id": 12, "delivered_units": 1, "unit_price": None}],
        purchase_variant=True,
    )
    evidence = _evidence([variant], product_variant_reconciliation=[{
        "variant_expected": 1, "variant_skipped": [], "variant_capture_count": 1}])
    plan = build_plan(SOURCE, _graph(), evidence, {})
    assert any(r["reason"] == "variant_reconciliation_mismatch" for r in plan["review"]), plan


def test_regular_price_lines_are_ignored_not_reviewed():
    price_list = _offer(offer_raw_text="Botox $12 per unit", regular_price=None, discount_price=12,
                        price_model="per_unit", items=[{"item_name": "Botox", "service_id": 12}])
    graph = _graph()
    graph["promotions"][0]["is_active"] = False
    graph["offers"][0]["is_active"] = False
    plan = build_plan(SOURCE, graph, _evidence([price_list]), {})
    assert plan["status"] == "ready" and plan["operations"] == [], plan
    assert [n["reason"] for n in plan["notes"]][-1] == "no_offers_and_no_live_rows"
