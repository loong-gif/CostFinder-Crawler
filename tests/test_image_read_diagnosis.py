import json
from pathlib import Path

import pytest

from utils.monitor_image_evidence import compare_reads

# 历史截图的两轮实际输出。Aura 和 The Aesthetic 只取涉及断言的卡片，保留原始分片坐标。
CASES = json.loads((Path(__file__).parent / "fixtures/image_read_pairs.json").read_text())


def compare(case, reverse=False):
    a, b = CASES[case]["a"], CASES[case]["b"]
    return compare_reads(b, a) if reverse else compare_reads(a, b)


@pytest.mark.parametrize("reverse", [False, True])
def test_same_card_with_different_qualifications_is_reported_once(reverse):
    result = compare("la_skin", reverse)
    assert not result["complete"] and not result["accepted"]
    assert len(result["rejected"]) == 2
    for issue in result["rejected"]:
        assert issue["reason"] == "image_identity_disagreement"
        assert len(issue["first"]) == len(issue["second"]) == 1
        assert "conditions" in issue["fields"]
        if issue["first"][0]["discount_percent"] == 15:
            assert "items" in issue["fields"]


@pytest.mark.parametrize("reverse", [False, True])
def test_empty_read_does_not_certify_four_missing_promotions(reverse):
    result = compare("aro", reverse)
    assert not result["complete"] and not result["accepted"]
    issue, = result["rejected"]
    assert issue["reason"] == "image_read_empty"
    assert result["incomplete_rounds"] == (["b"] if reverse else ["a"])
    assert len(issue["first" if reverse else "second"]) == 4


def test_repeated_footer_is_one_conflict_and_other_prices_have_no_match():
    result = compare("alani")
    assert not result["complete"] and not result["accepted"]
    conflicts = [i for i in result["rejected"] if i["reason"] == "image_offer_match_ambiguous"]
    assert len(conflicts) == 1
    assert len(conflicts[0]["first"]) == len(conflicts[0]["second"]) == 2
    assert "price_model" in conflicts[0]["fields"]
    unmatched = [i for i in result["rejected"] if i["reason"] == "image_unmatched"]
    assert sum(len(i["second"]) for i in unmatched) == 4
    assert not any(i["first"] for i in unmatched)


def test_amount_role_disagreement_keeps_the_independent_verified_offer():
    result = compare("aura")
    assert not result["complete"]
    good, = result["accepted"]
    assert good["offer_raw_text"] == "$1 off per unit of tox"
    package, amount = result["rejected"]
    assert package["reason"] == amount["reason"] == "image_read_disagreement"
    assert {"discount_amount", "discount_price"} <= set(amount["fields"])
    assert {"purchase_type", "min_items"} <= set(package["fields"])


@pytest.mark.parametrize("case,reason", [("aesthetic", "image_terms_incomplete"), ("austin", "image_quote_disagreement")])
def test_text_and_terms_still_block(case, reason):
    result = compare(case)
    assert not result["complete"] and not result["accepted"]
    issue, = result["rejected"]
    assert issue["reason"] == reason
