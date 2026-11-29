import os
import threading
import uuid

import pytest

from utils import decision_model
from utils.price_decisions import image_kind_question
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


def test_questions_are_answered_by_the_model_and_cached():
    # 测试缓存跨运行保留：状态文本带上本次运行唯一的订单号，保证这里真的请求了模型
    state = f"{STATE} Order #{uuid.uuid4().hex[:8]}."
    before = _stored()
    answers = decision_model.ask(state, {"queue": QUEUE, "damaged": DAMAGED})
    assert answers["queue"]["choice"] == "replacements" and answers["damaged"]["noul"] > 0.9
    assert _stored() == before + 2
    cached_answers = decision_model.ask(state, {"queue": QUEUE, "damaged": DAMAGED})
    assert cached_answers == answers
    assert _stored() == before + 2


def test_failed_startlux_falls_back_to_gemini_for_the_rest_of_the_process(monkeypatch):
    # StartLux 地址换成真实返回 404 的路径：请求失败后由 Gemini Decision 1 回答，回答按 Gemini 的键缓存
    monkeypatch.setattr(decision_model, "URL", "https://api.bamboonode.dev/v1/decisions-missing")
    monkeypatch.setattr(decision_model, "_STARTLUX_DOWN", threading.Event())
    state = f"{STATE} Order #{uuid.uuid4().hex[:8]}."
    answers = decision_model.ask(state, {"queue": QUEUE, "damaged": DAMAGED})
    assert answers["queue"]["choice"] == "replacements" and answers["damaged"]["noul"] > 0.9
    assert decision_model._STARTLUX_DOWN.is_set()
    with transaction(os.environ["COSTFINDER_DECISION_STATE"]) as db:
        row = db.execute("select model from decisions where key = ?",
                         (decision_model._key(state, DAMAGED, decision_model.FALLBACK_MODEL),)).fetchone()
    assert row["model"] == decision_model.FALLBACK_MODEL
    assert decision_model.ask(state, {"queue": QUEUE, "damaged": DAMAGED}) == answers


def test_answer_missing_required_field_is_invalid():
    questions = {"queue": QUEUE, "damaged": DAMAGED}
    complete = {"queue": {"choice": "billing"}, "damaged": {"noul": 0.2}}
    assert decision_model._answers({"answers": complete}, questions, served_model=None) == complete
    for broken in ({"queue": {"choice": "unknown"}, "damaged": {"noul": 0.2}},
                   {"queue": {"choice": "billing"}, "damaged": {"confidence": 0.8}}):
        with pytest.raises(decision_model.DecisionResponseInvalid):
            decision_model._answers({"answers": broken}, questions, served_model=None)


def test_image_question_uses_only_the_path_of_a_signed_url():
    signed = "https://user:password@cdn.example/images/IMG_0123.jpg?signature=example#fragment"
    question = image_kind_question(url=signed)
    assert 'Image path: "/images/IMG_0123.jpg"' in question["instructions"]
    assert question == image_kind_question(url="/images/IMG_0123.jpg")


def test_states_are_asked_in_parallel_in_order():
    first, second = decision_model.ask_many([(STATE, {"d": DAMAGED}),
                                             ("The mug arrived in perfect condition, thank you!", {"d": DAMAGED})])
    assert first["d"]["noul"] > 0.9 and second["d"]["noul"] < 0.1
