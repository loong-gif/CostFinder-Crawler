import json

from monitor_price_plan_support import RAW, _offer
from utils.monitor_offer_reextract import CORRECTION_KEY
from utils.monitor_offer_second_chance import _match_prior, _prior_by_key, second_chance
from utils.offer_fingerprint import normalize_offer_raw_text
from utils.monitor_price_plan_offer import offer_rejection


class ScriptedClient:
    """按调用次序返回固定 JSON，只顶替模型网络调用。"""

    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []

    def create_json_response(self, messages, *, json_schema=None):
        self.calls.append(messages)
        return self.responses.pop(0)


def _extracted(**changes):
    offer = _offer(**changes)
    offer["items"] = [{**i, "quantity": i["delivered_units"]} for i in offer["items"]]
    return offer


def _run(client, offers, tmp_path):
    return second_chance(client, {"type": "object"}, "system", RAW, RAW, offers, tmp_path)


def test_all_valid_offers_do_not_call_the_model(tmp_path):
    offers = [_extracted()]
    assert offer_rejection(offers[0], RAW) is None
    client = ScriptedClient()
    result, stats = _run(client, offers, tmp_path)
    assert result == offers and stats == {"rejected": 0, "recovered": 0, "prior_errors_used": []}
    assert client.calls == []


def test_rejected_offer_is_replaced_by_the_compliant_answer(tmp_path):
    rejected = _extracted(offer_raw_text="Botox 50 units special $350 for new guests")
    assert offer_rejection(rejected, RAW) is not None
    fixed = _extracted()
    client = ScriptedClient({"corrections": [{"rejected_index": 0, "offer": fixed}]})
    result, stats = _run(client, [rejected], tmp_path)
    assert result == [fixed] and stats == {"rejected": 1, "recovered": 1, "prior_errors_used": []}
    request = json.loads(client.calls[0][1]["content"])
    assert request["rejected_offers"][0]["offer"] == rejected and request["rejected_offers"][0]["index"] == 0
    assert request["rejected_offers"][0]["rejection_reason"] and request["rejected_offers"][0]["reason_explanation"]
    assert (tmp_path / "extraction_second_chance.json").exists()


def test_valid_offer_returned_again_is_not_duplicated(tmp_path):
    # 2026-11-24 的积压重处理：模型把已通过的 offer 一并返回，计划出现两条相同指纹的 offer，待执行 SQL 被唯一索引回滚
    page = RAW + "\nDysport 60 units Regular $600 Special $420"
    valid = _extracted()
    dysport = {"items": [{"item_name": "Dysport", "service_id": 13, "delivered_units": 60, "unit_price": 7, "quantity": 60}],
               "regular_price": 600, "discount_price": 420}
    rejected = _extracted(offer_raw_text="Dysport 60 units special $420 for new guests", **dysport)
    fixed = _extracted(offer_raw_text="Dysport 60 units Regular $600 Special $420", **dysport)
    assert offer_rejection(valid, page) is None and offer_rejection(rejected, page) and offer_rejection(fixed, page) is None
    client = ScriptedClient({"corrections": [{"rejected_index": 0, "offer": _extracted()},
                                             {"rejected_index": 1, "offer": fixed},
                                             {"rejected_index": 1, "offer": _extracted()}]})
    result, stats = second_chance(client, {"type": "object"}, "system", page, page, [valid, rejected], tmp_path)
    assert result == [valid, fixed] and stats == {"rejected": 1, "recovered": 1, "prior_errors_used": []}


def test_correction_that_renames_the_item_replaces_its_rejected_offer(tmp_path):
    # 改正只改了 item_name（只有价格的 "$350" → "Botox"）：按编号替换，不能与被拒原件并存
    rejected = _extracted(items=[{"item_name": "$350", "service_id": 12, "delivered_units": 50,
                                  "unit_price": 7, "quantity": 50}])
    assert offer_rejection(rejected, RAW) == "empty"
    fixed = _extracted()
    client = ScriptedClient({"corrections": [{"rejected_index": 0, "offer": fixed}]})
    result, stats = _run(client, [rejected], tmp_path)
    assert result == [fixed] and stats == {"rejected": 1, "recovered": 1, "prior_errors_used": []}


def test_correction_duplicating_a_kept_offer_is_not_used(tmp_path):
    valid = _extracted()
    rejected = _extracted(offer_raw_text="Botox 50 units special $350 for new guests")
    client = ScriptedClient({"corrections": [{"rejected_index": 1, "offer": _extracted()}]})
    result, stats = _run(client, [valid, rejected], tmp_path)
    assert result == [valid, rejected] and stats == {"rejected": 1, "recovered": 0, "prior_errors_used": []}


def test_same_offer_of_another_campaign_is_not_dropped_as_duplicate(tmp_path):
    from utils.monitor_offer_second_chance import _same_fact
    expired = _extracted(campaign_end_date="2026-06-30")
    current = _extracted(campaign_end_date="2026-12-31")
    assert not _same_fact(expired, current) and _same_fact(current, _extracted(campaign_end_date="2026-12-31"))


def test_offer_still_rejected_after_the_second_answer_keeps_the_original(tmp_path):
    rejected = _extracted(offer_raw_text="Botox 50 units special $350 for new guests")
    still_bad = _extracted(offer_raw_text="Botox 50 units special $300")
    client = ScriptedClient({"corrections": [{"rejected_index": 0, "offer": still_bad}]})
    result, stats = _run(client, [rejected], tmp_path)
    assert result == [rejected] and stats == {"rejected": 1, "recovered": 0, "prior_errors_used": []}
    assert len(client.calls) == 1


def test_same_service_items_are_rejected_and_the_explanation_asks_for_one_row(tmp_path):
    from utils.monitor_offer_second_chance import REASON_EXPLANATIONS
    page = "Buy 100 units of Xeomin, get 40 units free for $699."
    rejected = _extracted(
        offer_raw_text=page, regular_price=None, discount_price=699, is_package=True,
        items=[{"item_name": "Xeomin", "service_name": "Xeomin", "service_id": 21, "delivered_units": 100,
                "unit_price": None, "quantity": 100},
               {"item_name": "Complimentary Xeomin", "service_name": "Xeomin", "service_id": 21,
                "delivered_units": 40, "unit_price": None, "quantity": 40, "is_free": True}],
    )
    assert offer_rejection(rejected, page) == "duplicate_offer_service"
    explanation = REASON_EXPLANATIONS["duplicate_offer_service"]
    assert "one promo_offer_items row" in explanation
    assert "do not split a paid row and a complimentary row" in explanation
    fixed = _extracted(
        offer_raw_text=page, regular_price=None, discount_price=699, is_package=False,
        items=[{"item_name": "Xeomin", "service_name": "Xeomin", "service_id": 21, "delivered_units": 100,
                "unit_price": None, "quantity": 100}],
    )
    assert offer_rejection(fixed, page) is None
    client = ScriptedClient({"corrections": [{"rejected_index": 0, "offer": fixed}]})
    result, stats = second_chance(client, {"type": "object"}, "system", page, page, [rejected], tmp_path)
    assert result == [fixed] and stats["rejected"] == 1 and stats["recovered"] == 1
    request = json.loads(client.calls[0][1]["content"])
    assert request["rejected_offers"][0]["rejection_reason"] == "duplicate_offer_service"
    assert "one promo_offer_items row" in request["rejected_offers"][0]["reason_explanation"]


def test_reextract_request_includes_the_database_error(tmp_path):
    error = (
        "Failed to run sql query: ERROR:  P0001: batch_gate_failed: "
        "{\"G_units_in_text_not_delivered\": [{\"id\": 1, \"offer_raw_text\": \"Botox 50 units Regular $450 Special $350\"}]}"
    )
    offer = _extracted()
    assert offer_rejection(offer, RAW) is None
    prior = [{"guard": "batch_gate_failed", "offer_key": normalize_offer_raw_text(RAW),
              "offer_id": None, "error": error, "reextract_attempts": 0, "scope": "offer"}]
    fixed = _extracted(items=[{"item_name": "Botox", "service_id": 12, "delivered_units": 50,
                               "unit_price": 7, "quantity": 50}])
    client = ScriptedClient({"corrections": [{"rejected_index": 0, "offer": fixed}]})
    result, stats = second_chance(client, {"type": "object"}, "system", RAW, RAW, [offer], tmp_path,
                                  prior_errors=prior)
    identity = {"business_id": None, "offer_key": prior[0]["offer_key"], "offer_id": None}
    # 改正带上它改正的拒绝记录身份，计划只放行这一条
    assert result == [{**fixed, CORRECTION_KEY: {"identities": [identity]}}]
    assert stats["prior_errors_used"] == [prior[0]["offer_key"]]
    assert stats["prior_identities_used"] == [identity]
    assert stats["accepted_corrections"] == [{"index": 0, "identities": [identity]}]
    request = json.loads(client.calls[0][1]["content"])
    assert request["rejected_offers"][0]["database_error"] == error
    assert error in request["rejected_offers"][0]["reason_explanation"]


def test_prior_error_recorded_on_the_narrowed_stored_text_matches_the_raw_offer():
    """数据库拒绝记录的 offer_key 取自写入的（收窄后的）原文；抽取原文更长时也要对上这条记录。"""
    from utils.offer_price_context import narrow_offer_price_passage
    raw = "New Patient Special 40 units for $499. New patients $12/unit; Spa members $11/unit."
    page = "New Patient Specials\n" + raw + "\nBook now"
    offer = _offer(offer_raw_text=raw, discount_price=499, regular_price=None, price_model="total",
                   items=[{"item_name": "Botox", "quantity": 40, "unit_type": "unit", "unit_price": None}])
    narrowed = narrow_offer_price_passage(raw, page, 499)
    assert narrowed and normalize_offer_raw_text(narrowed) != normalize_offer_raw_text(raw)
    prior = [{"guard": "batch_gate_failed", "business_id": 7, "offer_key": normalize_offer_raw_text(narrowed),
              "offer_id": None, "error": "P0001: batch_gate_failed", "reextract_attempts": 0, "scope": "offer"}]
    assert _match_prior(_prior_by_key(prior), offer, page) == prior


def test_evidence_expired_prior_error_does_not_trigger_reextract(tmp_path):
    offer = _extracted()
    prior = [{"guard": "evidence_expired", "offer_key": normalize_offer_raw_text(RAW),
              "offer_id": 20, "error": "P0001: evidence_expired: captured 2026-11-24T00:00:00+00:00",
              "reextract_attempts": 0, "scope": "offer"}]
    client = ScriptedClient()
    result, stats = second_chance(client, {"type": "object"}, "system", RAW, RAW, [offer], tmp_path,
                                  prior_errors=prior)
    assert result == [offer] and stats == {"rejected": 0, "recovered": 0, "prior_errors_used": []}
    assert client.calls == []
