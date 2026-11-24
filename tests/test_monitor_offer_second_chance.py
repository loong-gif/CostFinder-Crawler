import json

from monitor_price_plan_support import RAW, _offer
from utils.monitor_offer_second_chance import second_chance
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
    assert result == offers and stats == {"rejected": 0, "recovered": 0}
    assert client.calls == []


def test_rejected_offer_is_replaced_by_the_compliant_answer(tmp_path):
    rejected = _extracted(offer_raw_text="Botox 50 units special $350 for new guests")
    assert offer_rejection(rejected, RAW) is not None
    fixed = _extracted()
    client = ScriptedClient({"corrections": [{"rejected_index": 0, "offer": fixed}]})
    result, stats = _run(client, [rejected], tmp_path)
    assert result == [fixed] and stats == {"rejected": 1, "recovered": 1}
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
    assert result == [valid, fixed] and stats == {"rejected": 1, "recovered": 1}


def test_correction_that_renames_the_item_replaces_its_rejected_offer(tmp_path):
    # 改正只改了 item_name（"Botox $350" → "Botox"）：按编号替换，不能与被拒原件并存
    rejected = _extracted(items=[{"item_name": "Botox $350", "service_id": 12, "delivered_units": 50,
                                  "unit_price": 7, "quantity": 50}])
    assert offer_rejection(rejected, RAW) == "price_or_discount_words"
    fixed = _extracted()
    client = ScriptedClient({"corrections": [{"rejected_index": 0, "offer": fixed}]})
    result, stats = _run(client, [rejected], tmp_path)
    assert result == [fixed] and stats == {"rejected": 1, "recovered": 1}


def test_correction_duplicating_a_kept_offer_is_not_used(tmp_path):
    valid = _extracted()
    rejected = _extracted(offer_raw_text="Botox 50 units special $350 for new guests")
    client = ScriptedClient({"corrections": [{"rejected_index": 1, "offer": _extracted()}]})
    result, stats = _run(client, [valid, rejected], tmp_path)
    assert result == [valid, rejected] and stats == {"rejected": 1, "recovered": 0}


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
    assert result == [rejected] and stats == {"rejected": 1, "recovered": 0}
    assert len(client.calls) == 1
