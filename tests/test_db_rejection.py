# 错误原文取自生产 pending_sql/rejected/ 下的 .error.txt
import pytest

from utils.db_rejection import is_content_rejection, is_extraction_rejection, localize, parse

PRICE_WORDS = r"""{"error":{"name":"HttpException","message":"Failed to run sql query: ERROR:  23514: item_rejected:price_or_discount_words: offer 18964 item $20 off your next visit\nCONTEXT:  PL/pgSQL function fn_guard_offer_item() line 10 at RAISE\nSQL statement \"insert into public.promo_offer_items (offer_item_id, item_name, service_id, delivered_units, unit_price, offer_id) values (v_item_1, '$20 off your next visit', NULL, NULL, NULL, v_offer_1)\"\nPL/pgSQL function inline_code_block line 52 at SQL statement\n"}}
"""
SECOND_ITEM = r"""{"error":{"name":"HttpException","message":"Failed to run sql query: ERROR:  23514: item_rejected:price_or_discount_words: offer 19135 item FREE\nCONTEXT:  PL/pgSQL function fn_guard_offer_item() line 10 at RAISE\nSQL statement \"insert into public.promo_offer_items (offer_item_id, item_name, service_id, delivered_units, unit_price, offer_id) values (v_item_2, 'FREE', NULL, 1, NULL, v_offer_1)\"\nPL/pgSQL function inline_code_block line 103 at SQL statement\n"}}
"""
PARENTHESIS = r"""{"error":{"name":"HttpException","message":"Failed to run sql query: ERROR:  23514: item_rejected:unbalanced_parenthesis: offer 19245 item Lip filler (Revanesse Lips\nCONTEXT:  PL/pgSQL function fn_guard_offer_item() line 10 at RAISE\nSQL statement \"insert into public.promo_offer_items (offer_item_id, item_name, service_id, delivered_units, unit_price, offer_id) values (v_item_6, 'Lip filler (Revanesse Lips', NULL, NULL, NULL, v_offer_6)\"\nPL/pgSQL function inline_code_block line 353 at SQL statement\n"}}
"""
NO_DISCOUNT_EXISTING = r"""{"error":{"name":"HttpException","message":"Failed to run sql query: ERROR:  23514: new row for relation \"promo_offer_master\" violates check constraint \"chk_promo_has_discount\"\nDETAIL:  Failing row contains (10137, 20% off Botox Injection From regular price for first-time patien..., null, null, null, null, f, 2026-09-17 10:26:52.755744+00, 2217, null, a8bbde2bb2cd52468e2c072e847939c93684b641, 3616, t, t, total, 2026-11-25 23:45:04.650041+00, {}, f).\nCONTEXT:  SQL statement \"update public.promo_offer_master set is_active = true where id = 10137\"\nPL/pgSQL function inline_code_block line 212 at SQL statement\n"}}
"""
NO_DISCOUNT_NEW = r"""{"error":{"name":"HttpException","message":"Failed to run sql query: ERROR:  23514: new row for relation \"promo_offer_master\" violates check constraint \"chk_promo_has_discount\"\nDETAIL:  Failing row contains (18490, Buy 2 Packages\nLesser value\nBuy 2 packages, get\n1 Free, null, null, null, null, f, 2026-11-14 17:06:18.146408+00, 3185, null, 6897f4bd097c15d05e500206fadc3ea9e74485ef, 3622, t, f, total, 2026-11-14 17:06:18.146408+00, {\"Buy 2 packages, get 1 Free (lesser value).\"}, t).\nCONTEXT:  SQL statement \"update public.promo_offer_master set is_active = true where id = v_offer_2\"\nPL/pgSQL function inline_code_block line 95 at SQL statement\n"}}
"""
FINGERPRINT = r"""{"error":{"name":"HttpException","message":"Failed to run sql query: ERROR:  23505: duplicate key value violates unique constraint \"idx_promo_offer_active_fingerprint\"\nDETAIL:  Key (offer_fingerprint)=(569f91a9e728753027ae00b18f117fd2387c5bc2) already exists.\nCONTEXT:  SQL statement \"update public.promo_offer_master set is_active = true where id = v_offer_2\"\nPL/pgSQL function inline_code_block line 76 at SQL statement\n"}}
"""
FINGERPRINT_IN_LINK_FILE = r"""{"error":{"name":"HttpException","message":"Failed to run sql query: ERROR:  23505: duplicate key value violates unique constraint \"idx_promo_offer_active_fingerprint\"\nDETAIL:  Key (offer_fingerprint)=(492f239a9f2e96e3e89c9c8720efd9b30612ec24) already exists.\nCONTEXT:  SQL statement \"update public.promo_offer_master as m\n     set offer_fingerprint = public.fn_build_offer_fingerprint(\n           public.fn_offer_source_key(m.membership_plan_id,m.promotion_id,m.business_id),\n           public.fn_offer_items_signature(m.id)\n             || '|new_customer:' || coalesce(m.is_new_customer_required::text,'null')\n             || '|conditions:' || coalesce(array_to_string(m.conditions,'||'),''),\n           m.discount_price,m.discount_amount,m.discount_percent\n         ),\n         updated_at = now()\n   where m.id = v_offer_id\"\nPL/pgSQL function fn_recompute_offer_fingerprint_from_items() line 6 at SQL statement\nSQL statement \"update public.promo_offer_items i set service_id = v_ref, updated_at = now() from public.promo_offer_master m, public.clinic_services s where i.offer_item_id = r.item_id and i.service_id is not distinct from r.current_id and m.id = i.offer_id and s.service_id = v_ref and s.business_id = m.business_id\"\nPL/pgSQL function inline_code_block line 17 at SQL statement\n"}}
"""
REQUESTED_ITEM = r"""{"error":{"name":"HttpException","message":"Failed to run sql query: ERROR:  P0001: requested_fields_changed: promo_offer_items -1\nCONTEXT:  PL/pgSQL function inline_code_block line 56 at RAISE\n"}}
"""
REQUESTED_OFFER = r"""{"error":{"name":"HttpException","message":"Failed to run sql query: ERROR:  P0001: requested_fields_changed: promo_offer_master -1\nCONTEXT:  PL/pgSQL function inline_code_block line 85 at RAISE\n"}}
"""
REQUESTED_PROMOTION = r"""{"error":{"name":"HttpException","message":"Failed to run sql query: ERROR:  P0001: requested_fields_changed: clinic_promotions 3618\nCONTEXT:  PL/pgSQL function inline_code_block line 93 at RAISE\n"}}
"""
BATCH_GATE = r"""{"error":{"name":"HttpException","message":"Failed to run sql query: ERROR:  P0001: batch_gate_failed: {\"G_units_in_text_not_delivered\": [{\"id\": 14820, \"offer_item_id\": 9691, \"offer_raw_text\": \"Get your first 15 units of Tox for $150\", \"delivered_units\": null}]}\nCONTEXT:  PL/pgSQL function inline_code_block line 125 at RAISE\n"}}
"""
HUB_CHILD = r"""{"error":{"name":"HttpException","message":"Failed to run sql query: ERROR:  23514: promotion_rejected:hub_child_url: https://mybiospa.com/specials-events/holiday-beauty-day must be written as its promotion hub URL\nCONTEXT:  PL/pgSQL function fn_guard_clinic_promotion() line 17 at RAISE\nSQL statement \"insert into public.clinic_promotions (promotion_id, business_id, source_url, is_active, promotion_content, is_offer_extracted, promotion_title, campaign_start_date, campaign_end_date) values (v_promotion_1, 2989, 'https://mybiospa.com/specials-events/holiday-beauty-day', true, '[\"15% off all skincare products\"]'::jsonb, false, 'Holiday Beauty Day', NULL, NULL)\"\nPL/pgSQL function inline_code_block line 49 at SQL statement\n"}}
"""
DUPLICATE_SOURCE = r"""{"error":{"name":"HttpException","message":"Failed to run sql query: ERROR:  23505: duplicate key value violates unique constraint \"uq_clinic_promotions_business_source_key\"\nDETAIL:  Key (business_id, fn_source_url_key(source_url))=(3600, skinnsuite.com/specials) already exists.\nCONTEXT:  SQL statement \"insert into public.clinic_promotions (promotion_id, business_id, source_url, is_active, promotion_content, is_offer_extracted, promotion_title, campaign_start_date, campaign_end_date) values (v_promotion_1, 3600, 'https://skinnsuite.com/specials', true,  E'[\"IV Drip \\\\u2013 BOGO 50% Off\"]'::jsonb, false, 'November Promotion', NULL, NULL)\"\nPL/pgSQL function inline_code_block line 45 at SQL statement\n"}}
"""
EVIDENCE_EXPIRED = r"""{"error":{"name":"HttpException","message":"Failed to run sql query: ERROR:  P0001: evidence_expired: captured 2026-11-22T10:53:09.984919+00:00\nCONTEXT:  PL/pgSQL function inline_code_block line 7 at RAISE\n"}}
"""
STALE_BEFORE = r"""{"error":{"name":"HttpException","message":"Failed to run sql query: ERROR:  P0001: stale_before: services membership\nCONTEXT:  PL/pgSQL function inline_code_block line 18 at RAISE\n"}}
"""
STALE_PLAN = r"""{"error":{"name":"HttpException","message":"Failed to run sql query: ERROR:  P0001: stale_plan: promotion https://beautyboostmedspa.com/packages\nCONTEXT:  PL/pgSQL function inline_code_block line 12 at RAISE\n"}}
"""
UNIQUE_SERVICE = r"""{"error":{"name":"HttpException","message":"Failed to run sql query: ERROR:  23505: duplicate key value violates unique constraint \"idx_offer_items_unique_offer_service\"\nDETAIL:  Key (offer_id, service_id)=(10, 21) already exists.\n"}}
"""
REVIEW_REJECTED = ("review_rejected: inserts biorevivespa.com/pages/black-friday-deals whose cards show regular price "
                   "equal to sale price and a gift card (no discount); planned by gemini-2.5-flash-lite seconds before "
                   "the switch to claude-sonnet-5-5; replan\n")
BODY_TOO_LARGE = ("request_body_too_large: 4 MB chain plan exceeds the Supabase MCP request limit; "
                  "re-planned as one file per branch\n")


def _op(table, op_id, **values):
    return {"table": table, "action": "insert" if op_id < 0 else "update", "id": op_id, "values": values}


def _offer(op_id, **values):
    return _op("promo_offer_master", op_id, **values)


def _item(op_id, offer_id):
    return _op("promo_offer_items", op_id, offer_id=offer_id)


def _plan(*operations, offers=(), items=()):
    return {"operations": list(operations), "before": {"offers": list(offers), "items": list(items)}}


def _at(scope, operation_id=None, offer_id=None):
    return {"scope": scope, "operation_id": operation_id, "offer_id": offer_id}


@pytest.mark.parametrize("text, sqlstate, guard", [
    (PRICE_WORDS, "23514", "item_rejected:price_or_discount_words"),
    (PARENTHESIS, "23514", "item_rejected:unbalanced_parenthesis"),
    (NO_DISCOUNT_EXISTING, "23514", "chk_promo_has_discount"),
    (NO_DISCOUNT_NEW, "23514", "chk_promo_has_discount"),
    (FINGERPRINT, "23505", "idx_promo_offer_active_fingerprint"),
    (REQUESTED_OFFER, "P0001", "requested_fields_changed"),
    (BATCH_GATE, "P0001", "batch_gate_failed"),
    (HUB_CHILD, "23514", "promotion_rejected:hub_child_url"),
    (DUPLICATE_SOURCE, "23505", "uq_clinic_promotions_business_source_key"),
    (REVIEW_REJECTED, None, "review_rejected"),
])
def test_content_rejections_are_parsed_and_classified(text, sqlstate, guard):
    parsed = parse(text)
    assert (parsed["sqlstate"], parsed["guard"]) == (sqlstate, guard)
    assert is_content_rejection(parsed)


@pytest.mark.parametrize("text, sqlstate, guard", [
    (EVIDENCE_EXPIRED, "P0001", "evidence_expired"),
    (STALE_BEFORE, "P0001", "stale_before"),
    (STALE_PLAN, "P0001", "stale_plan"),
    (BODY_TOO_LARGE, None, "request_body_too_large"),
])
def test_timing_and_transport_rejections_are_not_content_rejections(text, sqlstate, guard):
    parsed = parse(text)
    assert (parsed["sqlstate"], parsed["guard"]) == (sqlstate, guard)
    assert not is_content_rejection(parsed)
    assert localize(parsed, _plan()) == _at("file")


def test_message_and_context_come_from_the_json_error():
    parsed = parse(EVIDENCE_EXPIRED)
    assert parsed["message"].startswith("Failed to run sql query: ERROR:  P0001: evidence_expired")
    assert parsed["context"] == "PL/pgSQL function inline_code_block line 7 at RAISE"
    plain = parse(REVIEW_REJECTED)
    assert plain["message"] == REVIEW_REJECTED.strip() and plain["context"] is None


@pytest.mark.parametrize("text, operations, expected", [
    # 消息里的 offer 18964 是序列刚分配的 id，plan 中是 -1
    (PRICE_WORDS, [_offer(-1), _item(-1, -1)], _at("offer", -1, -1)),
    (SECOND_ITEM, [_offer(-1), _item(-1, -1), _item(-2, -1)], _at("offer", -2, -1)),
    (PARENTHESIS, [_offer(-6), _item(-6, -6)], _at("offer", -6, -6)),
    (NO_DISCOUNT_EXISTING, [_offer(10137, is_active=True)], _at("offer", 10137, 10137)),
    (NO_DISCOUNT_NEW, [_offer(-1), _offer(-2)], _at("offer", -2, -2)),
    (FINGERPRINT, [_offer(-2)], _at("offer", -2, -2)),
    (REQUESTED_ITEM, [_item(-1, 20)], _at("offer", -1, 20)),
    (REQUESTED_OFFER, [_offer(-1)], _at("offer", -1, -1)),
    (REQUESTED_PROMOTION, [_op("clinic_promotions", 3618, is_active=True)], _at("promotion", 3618)),
    (HUB_CHILD, [_op("clinic_promotions", -1)], _at("promotion", -1)),
    (DUPLICATE_SOURCE, [_op("clinic_promotions", -1)], _at("promotion", -1)),
])
def test_rejected_row_is_located_in_the_plan(text, operations, expected):
    assert localize(parse(text), _plan(*operations)) == expected


def test_failing_statement_without_a_single_row_blocks_the_whole_file():
    parsed = parse(FINGERPRINT_IN_LINK_FILE)
    assert parsed["guard"] == "idx_promo_offer_active_fingerprint" and is_content_rejection(parsed)
    assert localize(parsed, _plan()) == _at("file")


def test_batch_gate_row_of_an_existing_offer_is_matched_by_id():
    plan = _plan(_item(9691, 14820), offers=[{"id": 14820, "offer_raw_text": "Tox"}],
                 items=[{"offer_item_id": 9691, "offer_id": 14820}])
    assert localize(parse(BATCH_GATE), plan) == _at("offer", 14820, 14820)


def test_batch_gate_row_of_a_new_offer_is_matched_by_text():
    plan = _plan(_offer(-1, offer_raw_text="Facial $100"),
                 _offer(-2, offer_raw_text="Get your first 15 units of Tox for $150"))
    assert localize(parse(BATCH_GATE), plan) == _at("offer", -2, -2)
    assert localize(parse(BATCH_GATE), _plan(_offer(-1, offer_raw_text="Facial $100"))) == _at("file")


@pytest.mark.parametrize("text, expected", [
    (PRICE_WORDS, True),
    (UNIQUE_SERVICE, True),
    (PARENTHESIS, True),
    (BATCH_GATE, True),
    (NO_DISCOUNT_EXISTING, False),
    (FINGERPRINT, False),
    (HUB_CHILD, False),
    (EVIDENCE_EXPIRED, False),
    (STALE_BEFORE, False),
    (STALE_PLAN, False),
    (REVIEW_REJECTED, False),
    (BODY_TOO_LARGE, False),
    (REQUESTED_OFFER, False),
    (DUPLICATE_SOURCE, False),
])
def test_extraction_rejections_are_the_ones_sent_back_to_the_model(text, expected):
    assert is_extraction_rejection(parse(text)) is expected
