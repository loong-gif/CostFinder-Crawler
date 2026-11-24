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
    client = ScriptedClient({"offers": [fixed]})
    result, stats = _run(client, [rejected], tmp_path)
    assert result == [fixed] and stats == {"rejected": 1, "recovered": 1}
    request = json.loads(client.calls[0][1]["content"])
    assert request["rejected_offers"][0]["offer"] == rejected
    assert request["rejected_offers"][0]["rejection_reason"] and request["rejected_offers"][0]["reason_explanation"]
    assert (tmp_path / "extraction_second_chance.json").exists()


def test_offer_still_rejected_after_the_second_answer_keeps_the_original(tmp_path):
    rejected = _extracted(offer_raw_text="Botox 50 units special $350 for new guests")
    still_bad = _extracted(offer_raw_text="Botox 50 units special $300")
    client = ScriptedClient({"offers": [still_bad]})
    result, stats = _run(client, [rejected], tmp_path)
    assert result == [rejected] and stats == {"rejected": 1, "recovered": 0}
    assert len(client.calls) == 1
