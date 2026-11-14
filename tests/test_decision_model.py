import os
import uuid

from utils import decision_model
from utils.state_db import transaction

QUEUE = {"type": "choice", "instructions": "Which support queue should handle this message?",
         "criteria": {"billing": "Payment, invoice or refund questions.",
                      "replacements": "Damaged, missing or wrong items.",
                      "general": "Product questions and account updates."}}
DAMAGED = {"type": "noul", "instructions": "Did the item arrive damaged?"}
STATE = "The blue mug I ordered on Monday arrived cracked on Wednesday."


def _stored():
    with transaction(os.environ["COSTFINDER_DECISION_STATE"]) as db:
        return db.execute("select count(*) from decisions").fetchone()[0]


def test_questions_are_answered_by_the_model_and_cached(monkeypatch):
    # 测试缓存跨运行保留：状态文本带上本次运行唯一的订单号，保证这里真的请求了模型
    state = f"{STATE} Order #{uuid.uuid4().hex[:8]}."
    before = _stored()
    answers = decision_model.ask(state, {"queue": QUEUE, "damaged": DAMAGED})
    assert answers["queue"]["choice"] == "replacements" and answers["damaged"]["noul"] > 0.9
    assert _stored() == before + 2
    # 同一状态与问题再问时读缓存，不再请求
    monkeypatch.setattr(decision_model, "_post", lambda *args: (_ for _ in ()).throw(AssertionError("requested")))
    assert decision_model.choice(state, QUEUE) == "replacements"
    assert decision_model.probability(state, DAMAGED) == answers["damaged"]["noul"]


def test_states_are_asked_in_parallel_in_order():
    first, second = decision_model.ask_many([(STATE, {"d": DAMAGED}),
                                             ("The mug arrived in perfect condition, thank you!", {"d": DAMAGED})])
    assert first["d"]["noul"] > 0.9 and second["d"]["noul"] < 0.1
