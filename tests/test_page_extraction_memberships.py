from __future__ import annotations

import pytest
import requests

from page_extraction_support import (
    BUSINESS,
    EMPTY_STATE,
    UPDATED_AT,
    FailingLLM,
    FakeLLM,
    apply_text,
    entry_for,
    membership_item,
    membership_llm,
    membership_review,
    page,
    plan_for,
    promo_item,
    scrape,
)


def test_membership_identity_merges_case_variants_and_rejects_conflicts(tmp_path):
    url = "https://glow.example/membership/"
    md = "Glow Club $99 per month\nGlow Plus $150 per month, or $175 per month\n"
    items = [membership_item("Glow Club", 99), membership_item("glow club", 99), membership_item("Glow Plus", 150),
             membership_item("GLOW PLUS", 175)]
    review = membership_review(("Glow Club", ["Glow Club $99 per month"]),
                               ("Glow Plus", ["Glow Plus $150 per month, or $175 per month"]))
    plan = plan_for([page(url, "membership")], [scrape(url, md, "Members")], membership_llm(url, items, review), tmp_path)
    inserted = [e for e in plan["entries"] if e["action"] == "insert"]
    assert [e["membership_name"] for e in inserted] == ["Glow Club"]
    assert inserted[0]["source_url"] == "https://glow.example/membership"
    assert inserted[0]["target_key"] == {"business_id": BUSINESS, "source_url_key": "glow.example/membership",
                                          "membership_name_key": "glow club"}
    conflicts = [e for e in plan["entries"] if e["reason"] == "conflicting_duplicate_membership"]
    assert sorted(e["membership_price"] for e in conflicts) == [150, 175]


def test_plan_offered_only_in_another_city_is_not_written_for_this_clinic(tmp_path):
    from page_extraction_support import EMPTY_STATE
    url = "https://glow.example/membership"
    md = "GLOW CLUB\n$175 MONTH\nOffered in Denver only\nVIP\n$150 MONTH"
    review = membership_review(("GLOW CLUB", ["$175 MONTH", "Offered in Denver only"]), ("VIP", ["$150 MONTH"]))
    llm = membership_llm(url, [membership_item("GLOW CLUB", 175), membership_item("VIP", 150)], review)
    state = {**EMPTY_STATE, "cities": {BUSINESS: "Los Angeles"}}
    plan = plan_for([page(url, "membership")], [scrape(url, md, "Members")], llm, tmp_path, state=state)
    rows = {e["membership_name"]: e for e in plan["entries"] if e["kind"] == "membership"}
    assert (rows["GLOW CLUB"]["reason"], rows["GLOW CLUB"].get("offered_elsewhere_claim")) \
        == ("membership_offered_only_elsewhere", "Offered in Denver only")
    assert rows["VIP"]["reason"] != "membership_offered_only_elsewhere"


def test_duplicate_plan_name_in_source_inventory_requires_review(tmp_path):
    url = "https://glow.example/membership"
    md = "VIP\n$99 per month\nVIP\n$999 per year"
    review = membership_review(("VIP", ["$99 per month"]), ("VIP", ["$999 per year"]))
    plan = plan_for([page(url, "membership")], [scrape(url, md, "Members")],
                    membership_llm(url, [membership_item("VIP", 99)], review), tmp_path)
    row = entry_for(plan, kind="membership")
    assert (row["action"], row["reason"]) == ("rejected", "ambiguous_membership_source_inventory")


def test_membership_page_with_promotion_cards_writes_only_memberships(tmp_path):
    url = "https://glow.example/memberships"
    md = "VIP Membership $199 per month\nBotox Bonus\nSave 20% on Botox."
    review = {**membership_review(("VIP Membership", [])), "page_type": "mixed",
              "promotion_quotes": [{"title": "Botox Bonus", "lines": ["Save 20% on Botox."]}]}
    llm = FakeLLM({url: {"explanation": "x", "memberships": [membership_item("VIP Membership", 199)],
                         "promotions": [promo_item("Botox Bonus", "Save 20% on Botox.")]}}, {url: review})
    plan = plan_for([page(url, "membership")], [scrape(url, md, "Members")], llm, tmp_path)
    assert [e["kind"] for e in plan["entries"]] == ["membership"]


def test_membership_missing_from_source_inventory_is_written_without_benefits(tmp_path):
    url = "https://glow.example/membership"
    md = "VIP Membership $199 per month\nOne facial monthly"
    item = {**membership_item("VIP Membership", 199), "benefits": ["One facial monthly"]}
    review = membership_review(("VIP", ["One facial monthly"]))
    plan = plan_for([page(url, "membership")], [scrape(url, md, "Members")],
                    membership_llm(url, [item], review), tmp_path)
    row = entry_for(plan, kind="membership")
    assert (row["action"], row["membership_price"], row["benefits"]) == ("insert", 199, None)
    assert row["benefits_reason"] == "membership_missing_from_source_inventory"
    assert "benefits_quality" not in row and "ocr_status" not in row


def test_paraphrased_membership_claim_makes_the_benefit_inventory_incomplete(tmp_path):
    url = "https://glow.example/membership"
    md = "VIP $199 per month\nOne facial monthly"
    item = {**membership_item("VIP", 199), "benefits": ["One facial monthly"]}
    review = membership_review(("VIP", ["One facial monthly", "Two free peels"]))
    manifest = {url: {"status": "page_accessible", "complete": True, "claimResults": [
        {"recordType": "membership", "claim": claim, "status": "visible_match"}
        for claim in ("VIP", "VIP $199", "One facial monthly")]}}
    plan = plan_for([page(url, "membership")], [scrape(url, md, "Members")], membership_llm(url, [item], review),
                    tmp_path, manifest=manifest)
    row = entry_for(plan, kind="membership")
    # 复核中有一条权益不在页面上：清单不可信，会员照常写入费用，权益不判定为完整
    assert (row["action"], row["membership_price"], row["benefits"]) == ("insert", 199, None)
    assert row["benefits_reason"] == "membership_benefits_unverified"
    assert row["source_review"]["review"]["unverified_quotes"] == [
        {"membership_claims": {"name": "VIP", "claims": ["Two free peels"]}}]
    # 复核清单完整时同一页面的权益判定为完整
    complete = membership_review(("VIP", ["One facial monthly"]))
    verified = plan_for([page(url, "membership")], [scrape(url, md, "Members", fingerprint="c")],
                        membership_llm(url, [item], complete), tmp_path, manifest=manifest)
    assert entry_for(verified, kind="membership")["benefits"] == ["One facial monthly"]


def test_membership_name_or_fee_not_visible_in_the_render_is_rejected(tmp_path):
    url = "https://glow.example/membership"
    md = "Founders Beauty Bank $99 per month\nOne facial monthly"
    item = {**membership_item("Founders Beauty Bank", 99), "benefits": ["One facial monthly"]}
    review = membership_review(("Founders Beauty Bank", ["One facial monthly"]))
    # 渲染页面上只看到权益，方案名称与费用都不可见
    manifest = {url: {"status": "page_accessible", "complete": False, "claimResults": [
        {"recordType": "membership", "claim": "One facial monthly", "status": "visible_match"}]}}
    plan = plan_for([page(url, "membership")], [scrape(url, md, "Members")], membership_llm(url, [item], review),
                    tmp_path, manifest=manifest)
    row = entry_for(plan, kind="membership")
    assert (row["action"], row["reason"]) == ("rejected", "membership_name_or_fee_not_visible")


def test_rephrased_benefit_is_kept_and_a_benefit_with_a_price_not_on_the_page_is_dropped(tmp_path):
    from utils.membership_evidence import prepare_membership_write

    evidence = "VIP $199 per month\nOne complimentary facial each month\n20% off all skincare"
    item = {"membership_name": "VIP", "membership_price": 199,
            "benefits": ["One free facial every month", "20% off skincare products", "$50 off any filler"]}
    rendered = {"status": "page_accessible", "claimResults": [
        {"recordType": "membership", "claim": claim, "status": "visible_match"} for claim in item["benefits"]]}
    decision = prepare_membership_write(item, evidence, rendered)
    assert decision["accepted"] and decision["verified_benefits"] == ["One free facial every month",
                                                                      "20% off skincare products"]


def test_fee_on_the_line_after_the_plan_name_is_supported_by_the_render():
    from utils.membership_evidence import prepare_membership_write

    # markdown 中名称是标题、费用在下一段；只有渲染核验能证实「LUXE ESSENTIAL $249」
    evidence = "## LUXE ESSENTIAL\n\n$249 / MONTH\n\nWelcome Gifts"
    item = {"membership_name": "LUXE ESSENTIAL", "membership_price": 249, "benefits": ["Welcome Gifts"]}
    assert not prepare_membership_write(item, evidence, None)["accepted"]
    rendered = {"status": "page_accessible", "claimResults": [
        {"recordType": "membership", "claim": "LUXE ESSENTIAL $249", "status": "visible_match"},
        {"recordType": "membership", "claim": "Welcome Gifts", "status": "visible_match"}]}
    assert prepare_membership_write(item, evidence, rendered)["accepted"]
    # 清单中「名称 $费用」不可见时仍不成立
    rendered["claimResults"][0]["status"] = "not_visible"
    assert not prepare_membership_write(item, evidence, rendered)["accepted"]


def _stored_membership_plan(tmp_path, stored_status):
    url = "https://glow.example/membership"
    old = {"plan_id": 3, "membership_name": "Glow Club", "membership_price": 99.0, "billing_period": "monthly",
           "minimum_commitment_months": None, "benefits": ["Old perk"], "updated_at": UPDATED_AT}
    state = {**EMPTY_STATE, "memberships": {(BUSINESS, "glow.example/membership", "glow club"): old}}
    manifest = {url: {"status": "page_accessible", "claimResults": [
        {"recordType": "membership", "claim": "Glow Club", "status": "visible_match"},
        {"recordType": "membership", "claim": "Glow Club $99", "status": "visible_match"},
        {"recordType": "membership", "claim": "Old perk", "status": stored_status}]}}
    llm = membership_llm(url, [membership_item("Glow Club", 99)], membership_review(("Glow Club", [])))
    plan = plan_for([page(url, "membership")], [scrape(url, "Glow Club $99 per month\n", "Members")], llm, tmp_path,
                    manifest=manifest, state=state)
    return plan, manifest


def test_stored_benefits_not_visible_in_the_render_are_cleared(tmp_path):
    from utils.visibility_manifest import build_shard

    plan, manifest = _stored_membership_plan(tmp_path, "not_visible")
    row = entry_for(plan, kind="membership")
    assert (row["action"], row["benefits"], row["clear_benefits"]) == ("update", None, True)
    assert row["benefits_reason"] == "membership_benefits_unverified"
    text = apply_text(plan, manifest)
    assert "benefits = excluded.benefits" in text and "coalesce(excluded.benefits" not in text
    # 库中已有的权益进入可见性分片，由渲染核验
    lines = [c["line"] for item in build_shard(plan, "run")["items"] for c in item["claims"]]
    assert "Old perk" in lines


def test_stored_benefits_visible_in_the_render_are_kept(tmp_path):
    plan, _ = _stored_membership_plan(tmp_path, "visible_match")
    row = entry_for(plan, kind="membership")
    assert (row["action"], row["clear_benefits"]) == ("unchanged", False)


def test_membership_fee_not_supported_is_rejected(tmp_path):
    url = "https://glow.example/membership"
    review = membership_review(("Glow Club", []))
    plan = plan_for([page(url, "membership")], [scrape(url, "Glow Club\nno prices here", "Members")],
                    membership_llm(url, [membership_item("Glow Club", 99)], review), tmp_path)
    assert entry_for(plan, action="rejected")["reason"] == "membership_fee_not_supported_by_named_evidence"


def test_invalid_membership_answer_rejects_only_its_page_and_is_not_cached(tmp_path):
    good, bad = "https://glow.example/membership", "https://glow.example/club"
    review = membership_review(("Glow Club", []))
    llm = FakeLLM({good: {"explanation": "x", "memberships": [membership_item("Glow Club", 99)]},
                   bad: {"explanation": "x"}}, {good: review, bad: review})
    scrapes = [scrape(url, "Glow Club $99 per month\n", "Members") for url in (good, bad)]
    plan = plan_for([page(good, "membership"), page(bad, "membership")], scrapes, llm, tmp_path)
    assert entry_for(plan, source_url=bad)["reason"] == "llm_payload_invalid"
    assert entry_for(plan, source_url=good)["action"] == "insert"
    assert len(list((tmp_path / "cache").glob("membership-*.json"))) == 1


@pytest.mark.parametrize("error", [requests.exceptions.ReadTimeout("read timed out"),
                                   requests.exceptions.ConnectionError("connection refused")])
def test_service_failure_during_membership_extraction_fails_the_command(tmp_path, error):
    url = "https://glow.example/membership"
    llm = FailingLLM(membership_llm(url, [], membership_review(("Glow Club", []))), url, error)
    with pytest.raises(type(error)):
        plan_for([page(url, "membership")], [scrape(url, "Glow Club $99 per month\n", "Members")], llm, tmp_path)
