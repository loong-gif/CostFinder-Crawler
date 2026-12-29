import json
from pathlib import Path

from dotenv import load_dotenv

from utils import decision_model as model
from utils import decision_questions as questions


def test_cpa_understands_historical_offer_terms():
    load_dotenv(model.PROJECT_ROOT / ".env")
    cases = json.loads((Path(__file__).parent / "fixtures/image_read_pairs.json").read_text())
    new_client = cases["alani"]["a"]["offers"][0]["offer_raw_text"]
    package, unit, savings = [offer["offer_raw_text"] for offer in cases["aura"]["a"]["offers"]]
    membership = cases["austin"]["a"]["offers"][0]["offer_raw_text"]
    answers = model._post_cpa(questions.OFFER_STATE, {
        "first": questions.new_customer_question(new_client),
        "member": questions.membership_question(membership),
        "package": questions.offer_kind_question(package),
        "unit": questions.offer_kind_question(unit),
        "sale": questions.sale_amount_question(savings),
    })
    assert answers["first"]["noul"] >= 0.5
    assert answers["member"]["noul"] >= 0.5
    assert answers["package"]["choice"] == answers["unit"]["choice"] == "promotion"
    assert answers["sale"]["noul"] < 0.5
