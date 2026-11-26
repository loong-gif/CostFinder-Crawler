# 排版与格式差异不再整条拒绝 offer；价格、数字与否定词的差异照旧拒绝。页面文字取自监控主机被拒的真实页面。
from __future__ import annotations

import pytest

from monitor_price_plan_support import RAW, SOURCE, _evidence, _graph, _offer
from utils.db_write_rules import stored_item_name_problem
from utils.monitor_price_plan import build_plan
from utils.offer_evidence_validator import validate_offer_evidence
from utils.render_review import claim_matches

LIQUID_BEAUTY = ("New\nPatient Offer\n$65 Off Botox Treatment\nView Offer Details\nfor the New Patient Offer\n"
                 "Available for first-time patients. A consultation is required to determine if this treatment is "
                 "appropriate for you.\nAllē\nFlash Sale")
REMARKABLE = ("Price list\nEvery new client\noffer.\nFirst-visit pricing at our Henderson med spa. One offer per "
              "treatment, for first-time clients.\nXeomin (50 units)\n$8 per unit, 50-unit minimum\n$399\n"
              "Laser hair removal\nTwo small areas or one medium area\n$49.99\nMelasma treatment\n"
              "Skin analysis and first treatment\n$99\nFlexible payments\nPay over\ntime.")
SCULPTRA_PAGE = ("Sculptra Package special $1,800 for 3 vials. The Sculptra package must be used within 12 months of "
                 "purchase. The Sculptra package is refundable within 30 days.")


def _no_rows_graph():
    graph = _graph()
    graph.update(promotions=[], offers=[], items=[])
    return graph


def _inserted(plan, table):
    return [op["values"] for op in plan["operations"] if op["table"] == table]


ALLE_OFFER = ("$50 off a future JUVÉDERM® Collection of Fillers treatment when you redeem a gift card from your "
              "Allē Wallet between 12/1 and 12/31")


@pytest.mark.parametrize("raw, name, prices", [
    ("$20 off your next visit", "$20 off your next visit", {"discount_amount": 20}),
    (ALLE_OFFER, ALLE_OFFER, {"discount_amount": 50}),
    ("Lip filler (Revanesse Lips) Regular $600 Special $450", "Lip filler (Revanesse Lips",
     {"regular_price": 600, "discount_price": 450}),
])
def test_item_name_the_database_rejects_is_cleaned_and_written(raw, name, prices):
    offer = _offer(offer_raw_text=raw, items=[{"item_name": name}],
                   **{"regular_price": None, "discount_price": None, **prices})
    plan = build_plan(SOURCE, _no_rows_graph(), _evidence([offer]), {})
    assert plan["status"] == "ready" and plan["review"] == [], plan
    [item] = _inserted(plan, "promo_offer_items")
    assert stored_item_name_problem(item["item_name"], raw) == ""


@pytest.mark.parametrize("changes, reason", [
    # 名称只有价格措辞
    ({"offer_raw_text": "Chemical peel 15% off", "discount_percent": 15,
      "items": [{"item_name": "15% off"}]}, "empty"),
    # 原文写明 40 units 而没有 item 交付这个数量（批次门禁 G）
    ({"offer_raw_text": "Dysport 40 units Regular $450 Special $350", "regular_price": 450, "discount_price": 350,
      "items": [{"item_name": "Dysport"}]}, "units_in_text_not_delivered"),
])
def test_offer_the_database_would_reject_does_not_block_the_other_offer(changes, reason):
    rejected = _offer(**{"regular_price": None, "discount_price": None, **changes})
    plan = build_plan(SOURCE, _no_rows_graph(), _evidence([rejected, _offer()]), {})
    assert plan["status"] == "ready", plan
    assert plan["review"] == [{"reason": reason, "offer_index": 0, "blocking": False}]
    assert [row["offer_raw_text"] for row in _inserted(plan, "promo_offer_master")] == [RAW]


def test_bonus_offer_without_a_discount_field_is_not_written():
    bonus = _offer(offer_raw_text="Buy 2 packages, get 1 Free", regular_price=None, discount_price=None,
                   items=[{"item_name": "Packages", "delivered_units": 3}])
    plan = build_plan(SOURCE, _no_rows_graph(), _evidence([bonus, _offer()]), {})
    assert plan["status"] == "ready", plan
    assert {"reason": "no_supported_discount_field", "offer_index": 0, "blocking": False} in plan["notes"]
    assert [row["offer_raw_text"] for row in _inserted(plan, "promo_offer_master")] == [RAW]


def test_button_text_between_offer_lines_does_not_break_the_quote():
    raw = ("$65 Off Botox Treatment Available for first-time patients. A consultation is required to determine "
           "if this treatment is appropriate for you.")
    offer = _offer(offer_raw_text=raw, regular_price=None, discount_price=None, discount_amount=65,
                   is_new_customer_required=True, items=[{"item_name": "Botox", "service_id": 12}])
    plan = build_plan(SOURCE, _no_rows_graph(), _evidence([offer], markdown=LIQUID_BEAUTY), {})
    assert plan["status"] == "ready" and plan["review"] == [], plan
    assert _inserted(plan, "promo_offer_master")[0]["offer_raw_text"] == raw


def test_quote_joining_two_lines_across_page_content_is_still_rejected():
    raw = "$65 Off Botox Treatment Flash Sale"
    decision = validate_offer_evidence(_offer(offer_raw_text=raw), LIQUID_BEAUTY)
    assert decision.reason == "offer_raw_text_not_supported"


def test_section_heading_above_the_offer_supports_the_new_customer_flag():
    # remarkablelv.com/specials：渲染文本没有标题层级，价目表上方写着 "for first-time clients"，卡片本身没写
    offer = _offer(offer_raw_text="Melasma treatment Skin analysis and first treatment $99", regular_price=None,
                   discount_price=99, is_new_customer_required=True,
                   items=[{"item_name": "Melasma treatment", "service_id": None}])
    plan = build_plan(SOURCE, _no_rows_graph(), _evidence([offer], markdown=REMARKABLE), {})
    assert plan["status"] == "ready" and plan["review"] == [], plan
    assert _inserted(plan, "promo_offer_master")[0]["is_new_customer_required"] is True


def _sculptra(evidence: str):
    offer = _offer(offer_raw_text="Sculptra Package special $1,800 for 3 vials", regular_price=None,
                   discount_price=1800, conditions=[{"requirement": "Use within 12 months", "evidence": evidence}],
                   items=[{"service_name": "Sculptra", "quantity": None}])
    return validate_offer_evidence(offer, SCULPTRA_PAGE)


def test_condition_quote_with_a_changed_article_is_accepted():
    decision = _sculptra("This Sculptra package must be used within 12 months of purchase.")
    assert decision.accepted, decision
    assert decision.offer["conditions"] == ["Use within 12 months"]


def test_condition_quote_with_a_changed_number_or_negation_is_rejected():
    assert _sculptra("The Sculptra package must be used within 6 months of purchase.").reason == \
        "invalid_conditions_evidence"
    assert _sculptra("The Sculptra package is not refundable within 30 days.").reason == "invalid_conditions_evidence"


def _price_issues(raw: str, **prices):
    offer = _offer(offer_raw_text=raw, items=[{"item_name": "Treatment", "quantity": None}],
                   **{"regular_price": None, "discount_price": None, "discount_amount": None,
                      "discount_percent": None, **prices})
    decision = validate_offer_evidence(offer, raw)
    return {issue.field for issue in decision.issues} & {"regular_price", "discount_price", "discount_amount",
                                                          "discount_percent"}


def test_prices_whose_role_the_page_states_are_accepted():
    # californiacosmetics.com、topangabeauty.com、beautiquebeautiful.com：页面写明原价标签，或写明的节省与两个金额之差一致
    assert _price_issues("SKINVIVE Regular retail $749 Holiday Edit price $599 You save $150",
                         regular_price=749, discount_price=599, discount_amount=150) == set()
    assert _price_issues("XERF Body Area Skin Tightening $1,750 $2,200 Save 20%",
                         regular_price=2200, discount_price=1750, discount_percent=20) == set()
    assert _price_issues("EXION Series of 4 Treatments $3,000.00 Only: $2,499.00 YOU SAVE $501.00",
                         regular_price=3000, discount_price=2499, discount_amount=501) == set()


def test_prices_the_model_derived_are_still_rejected():
    # med-laser-aesthetics.com 把各项价格相加成原价；halestormaesthetics.com 自己算出节省金额
    assert "regular_price" in _price_issues(
        "The Package is only $950, which is a savings of $725: Treatment ($75) Laser ($1,000) Peel ($600)",
        regular_price=1675, discount_price=950, discount_amount=725)
    # 节省金额本身不能与成交价配成「原价 / 现价」
    assert _price_issues("Botox only $100, save $50", regular_price=100, discount_price=50) >= {
        "regular_price", "discount_price"}
    assert "discount_amount" in _price_issues(
        "SCULPTRA SPECIAL $1,600 Purchase 2 vials and receive 1 syringe FREE. $2,400 Total Value | Your Price: $1,600",
        regular_price=2400, discount_price=1600, discount_amount=800)


def test_amount_split_over_lines_is_visible():
    page = ["Body Contouring Arms Package", "Regular price", "$", "1,350", ".00", "Sale price", "$", "900", ".00"]
    claim = "Body Contouring Arms Package\nRegular price\n$1,350.00\nSale price\n$900.00"
    assert claim_matches({"line": claim}, page)
    assert not claim_matches({"line": claim.replace("900", "800")}, page)


def test_value_label_written_on_the_page_is_visible():
    page = ["Swimsuit Season: Laser Hair Removal Special",
            "Purchase any Bikini or Brazilian laser series and receive a free Underarm Series — a $525 value."]
    assert claim_matches({"line": "Receive a free Underarm Series — a $525 value with any Bikini series"}, page)
    # 页面没写的原价标签仍须有更低的金额相邻
    assert not claim_matches({"line": "Underarm Series regular price $525"}, page)
