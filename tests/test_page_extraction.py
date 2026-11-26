from __future__ import annotations

import hashlib
import json

import pytest

from page_extraction_support import (
    BOTOX,
    BOTOX_PAGE,
    BUSINESS,
    EMPTY_STATE,
    NAMES,
    UPDATED_AT,
    FakeLLM,
    apply_text,
    entry_for,
    membership_item,
    membership_llm,
    membership_review,
    page,
    plan_for,
    promo_llm,
    scrape,
    visible,
)
from scripts.extract_pages import write_apply
from utils import pipeline_db
from utils.page_extraction import render_apply
from utils.page_extraction_snapshot import database_state, load_decision_pages, snapshot_tables_for_pages


def test_load_decision_pages_keeps_added_pages_and_maps_kinds():
    payload = {"decisions": [
        {"url": "https://a.example/specials", "business_id": 1, "kind": "promotion", "decision": "add"},
        {"url": "https://a.example/membership", "business_id": 1, "kind": "membership", "decision": "add"},
        {"url": "https://a.example/menu", "business_id": 1, "kind": "pricing", "decision": "add"},
        {"url": "https://a.example/old", "business_id": 1, "kind": "promotion", "decision": "skip"},
        {"url": "https://b.example/specials", "business_id": 2, "kind": "promotion", "decision": "add"},
    ]}
    pages = load_decision_pages(payload, business_ids={1})
    assert [(p["url"], p["kind"]) for p in pages] == [
        ("https://a.example/membership", "membership"), ("https://a.example/menu", "promotion"),
        ("https://a.example/specials", "promotion")]
    assert len(load_decision_pages(payload, limit=1)) == 1


def test_plan_is_json_serializable_and_summarized(tmp_path):
    url = "https://glow.example/promo"
    plan = plan_for([page(url)], [scrape(url, BOTOX, "Glow Clinic Botox Promo")], promo_llm({url: BOTOX_PAGE}), tmp_path)
    loaded = json.loads(json.dumps(plan))
    assert loaded["summary"] == {"promotion:insert": 1}
    row = loaded["entries"][0]
    assert {"business_id", "source_url", "target_key", "title", "content", "campaign_start_date",
            "campaign_end_date", "action", "reason"} <= set(row)


def test_render_apply_requires_same_manifest_and_upserts_by_identity(tmp_path):
    url = "https://glow.example/promo"
    llm = promo_llm({url: BOTOX_PAGE})
    scrapes = [scrape(url, BOTOX, "Glow Clinic Botox Promo")]
    unchecked = plan_for([page(url)], scrapes, llm, tmp_path)
    with pytest.raises(RuntimeError, match="plan_without_visibility_manifest"):
        render_apply(unchecked, {})
    manifest = {url: visible(BOTOX)}
    plan = plan_for([page(url)], scrapes, llm, tmp_path, manifest=manifest)
    with pytest.raises(RuntimeError, match="visibility_manifest_changed"):
        render_apply(plan, {})
    text = apply_text(json.loads(json.dumps(plan)), manifest)
    assert text.count("do $pipeline$") == 1 and text.rstrip().endswith("$pipeline$;")
    assert "on conflict (business_id, public.fn_source_url_key(source_url))" in text
    assert "'https://glow.example/promo'" in text and "'Glow Clinic Botox Promo'" in text
    assert "E'[\"Botox Bonus\\\\nSave 20% on Botox.\"]'::jsonb" in text
    # 计划时目标行不存在：先核对仍不存在，再 upsert，并要求确实是插入
    assert "perform 1 from public.clinic_promotions where business_id = 1" in text
    assert text.index("raise exception 'stale_plan") < text.index("insert into public.clinic_promotions")
    assert "if v_inserted is distinct from true then raise exception" in text
    assert f"visibility manifest sha256 {plan['visibility_manifest_sha256']}" in text
    # 执行时第一条语句核对页面抓取时间：超过证据时长即整体回滚
    assert plan["entries"][0]["evidence_at"] == "2026-10-29T00:00:00+00:00"
    body = text.split("begin", 1)[1]
    assert body.lstrip().startswith("if now() - '2026-10-29T00:00:00+00:00'::timestamptz > interval '24 hours' then "
                                    "raise exception 'evidence_expired")
    untimed = json.loads(json.dumps(plan))
    untimed["entries"][0]["evidence_at"] = None
    assert render_apply(untimed, manifest) == ({}, {"glow.example/promo": "no_evidence_time"})


def test_branches_sharing_a_page_each_get_a_promotion_written_in_one_loop(tmp_path):
    url = "https://glow.example/promo"
    manifest = {url: visible(BOTOX)}
    state = {**EMPTY_STATE, "names": {1: "Glow Clinic Irvine", 2: "Glow Clinic Tustin", 3: "Glow Clinic Orange"}}
    pages = load_decision_pages({"decisions": [{"url": url, "business_id": b, "decision": "add", "kind": "promotion"}
                                               for b in (1, 2, 3, 2)]})
    assert [p["business_id"] for p in pages] == [1, 2, 3]
    plan = plan_for(pages, [scrape(url, BOTOX, "Glow Clinic Botox Promo")], promo_llm({url: BOTOX_PAGE}),
                    tmp_path, manifest=manifest, state=state)
    assert [(e["business_id"], e["action"]) for e in plan["entries"]] == [(1, "insert"), (2, "insert"), (3, "insert")]
    assert len({json.dumps(e["content"]) for e in plan["entries"]}) == 1
    text = apply_text(plan, manifest)
    # 三家分店的内容只写一次，按商家循环写入，循环内逐家核对
    assert text.count("insert into public.clinic_promotions") == 1
    assert "for v_i in 1..3 loop" in text and "v_business_id := ('{1,2,3}'::int2[]::bigint[])[v_i];" in text
    assert "where business_id = v_business_id and public.fn_source_url_key(source_url)" in text
    assert "writes {\"promotion:insert\": 3}" in text

    # 已有行的同内容更新同样合并：逐家锁定并核对计划时的 updated_at，写入结果必须是更新
    old = {"promotion_id": 7, "promotion_title": "Old", "promotion_content": ["x"], "campaign_start_date": None,
           "campaign_end_date": None, "is_active": True, "updated_at": UPDATED_AT}
    state = {**state, "promotions": {(b, "glow.example/promo"): {**old, "promotion_id": 6 + b} for b in (1, 2, 3)}}
    plan = plan_for(pages, [scrape(url, BOTOX, "Glow Clinic Botox Promo")], promo_llm({url: BOTOX_PAGE}),
                    tmp_path / "update", manifest=manifest, state=state)
    text = apply_text(plan, manifest)
    assert text.count("insert into public.clinic_promotions") == 1 and "for update;" in text
    assert "is distinct from ('{2026-10-01T00:00:00+00:00" in text and "::timestamptz[])[v_i]" in text
    assert "if v_inserted is distinct from false then raise exception" in text
    assert "writes {\"promotion:update\": 3}" in text


def test_render_apply_checks_updated_at_for_existing_rows_and_memberships(tmp_path):
    url = "https://glow.example/promo"
    manifest = {url: visible(BOTOX)}
    old = {"promotion_id": 7, "promotion_title": "Old", "promotion_content": ["x"], "campaign_start_date": None,
           "campaign_end_date": None, "is_active": True, "updated_at": UPDATED_AT}
    state = {**EMPTY_STATE, "promotions": {(BUSINESS, "glow.example/promo"): old}}
    plan = plan_for([page(url)], [scrape(url, BOTOX, "Glow Clinic Botox Promo")], promo_llm({url: BOTOX_PAGE}),
                    tmp_path, manifest=manifest, state=state)
    text = apply_text(plan, manifest)
    assert "'2026-10-01T00:00:00+00:00'::timestamptz" in text and "for update;" in text
    assert "if v_inserted is distinct from false then raise exception" in text

    murl = "https://glow.example/membership"
    mold = {"plan_id": 3, "membership_name": "Glow Club", "membership_price": 80.0, "billing_period": "monthly",
            "minimum_commitment_months": None, "benefits": None, "updated_at": UPDATED_AT}
    mstate = {**EMPTY_STATE, "memberships": {(BUSINESS, "glow.example/membership", "glow club"): mold}}
    mvisible = {"status": "page_accessible", "claimResults": [
        {"recordType": "membership", "claim": claim, "status": "visible_match"} for claim in ("Glow Club", "Glow Club $99")]}
    mllm = membership_llm(murl, [membership_item("Glow Club", 99)], membership_review(("Glow Club", [])))
    mplan = plan_for([page(murl, "membership")], [scrape(murl, "Glow Club $99 per month\n", "Members")], mllm, tmp_path,
                     manifest={murl: mvisible}, state=mstate)
    mtext = apply_text(mplan, {murl: mvisible})
    assert "lower(btrim(membership_name)) = lower(btrim('Glow Club'))" in mtext
    assert "on conflict (business_id, public.fn_source_url_key(source_url), lower(btrim(membership_name)))" in mtext
    assert "'2026-10-01T00:00:00+00:00'::timestamptz" in mtext


PROMO, DEALS = "https://glow.example/promo", "https://glow.example/deals"


def _two_page_plan(tmp_path, *, captured=("2026-10-29T00:00:00+00:00", "2026-10-30T06:00:00+00:00")):
    manifest = {PROMO: visible(BOTOX), DEALS: visible(BOTOX)}
    scrapes = [{**scrape(url, BOTOX, "Glow Clinic Botox Promo"), "updated_at": stamp}
               for url, stamp in zip((PROMO, DEALS), captured)]
    plan = plan_for([page(PROMO), page(DEALS)], scrapes, promo_llm({PROMO: BOTOX_PAGE, DEALS: BOTOX_PAGE}),
                    tmp_path, manifest=manifest)
    return plan, manifest


def test_each_page_gets_its_own_transaction_and_evidence_time(tmp_path):
    plan, manifest = _two_page_plan(tmp_path)
    files, rejected = render_apply(plan, manifest)
    assert not rejected and sorted(files) == ["glow.example/deals", "glow.example/promo"]
    promo, deals = files["glow.example/promo"], files["glow.example/deals"]
    assert "evidence_at 2026-10-29T00:00:00+00:00" in promo and "2026-10-30T06:00:00" not in promo
    assert "evidence_at 2026-10-30T06:00:00+00:00" in deals and "2026-10-29T00:00:00" not in deals
    assert PROMO in promo and DEALS not in promo and DEALS in deals and PROMO not in deals
    assert promo.count("do $pipeline$") == deals.count("do $pipeline$") == 1


def test_page_without_capture_time_is_rejected_alone(tmp_path):
    plan, manifest = _two_page_plan(tmp_path, captured=("", "2026-10-30T06:00:00+00:00"))
    files, rejected = render_apply(plan, manifest)
    assert list(files) == ["glow.example/deals"] and rejected == {"glow.example/promo": "no_evidence_time"}


def test_apply_sql_writes_one_file_per_page_and_records_pages_rejected_at_render(tmp_path):
    plan, manifest = _two_page_plan(tmp_path / "llm")
    entry_for(plan, source_url=PROMO)["campaign_end_date"] = "2020-01-31"
    plan_path = pipeline_db.write_text(tmp_path / "plan.json", json.dumps(plan))
    pipeline_db.write_text(tmp_path / "visibility_manifest.json", json.dumps(manifest))
    stale = pipeline_db.write_text(tmp_path / "apply" / "stale.sql", "select 1;")
    paths = write_apply(plan_path)
    # 过期的页面只拒该页：另一页照常生成文件
    name = hashlib.sha256(b"glow.example/deals").hexdigest()[:16] + ".sql"
    assert paths == [tmp_path / "apply" / name] and not stale.exists()
    assert "plan sha256 " in paths[0].read_text() and DEALS in paths[0].read_text()
    saved = json.loads(plan_path.read_text())
    expired = entry_for(saved, source_url=PROMO)
    assert (expired["action"], expired["reason"]) == ("rejected", "expired_campaign")
    assert entry_for(saved, source_url=DEALS)["action"] == "insert"
    assert saved["summary"] == {"promotion:insert": 1, "promotion:rejected": 1}


def test_unknown_business_rejects_only_its_page_without_asking_the_model(tmp_path):
    llm = promo_llm({PROMO: BOTOX_PAGE})
    pages = [page(PROMO), {**page(DEALS), "business_id": 2}]
    scrapes = [scrape(PROMO, BOTOX, "Glow Clinic Botox Promo"), scrape(DEALS, BOTOX, "Other Botox Promo")]
    plan = plan_for(pages, scrapes, llm, tmp_path)
    row = entry_for(plan, source_url=DEALS)
    assert (row["action"], row["reason"]) == ("rejected", "unknown_business_id")
    assert entry_for(plan, source_url=PROMO)["action"] == "insert"
    assert llm.calls == 2  # 只有已知商家页面的来源复核与抽取


def test_duplicate_and_incomplete_identities_reject_only_the_related_pages(tmp_path):
    club, nameless = "https://glow.example/membership", "https://glow.example/club"
    promotion = {"business_id": BUSINESS, "source_url": PROMO, "is_active": True, "updated_at": UPDATED_AT}
    member = {"business_id": BUSINESS, "source_url": club, "membership_name": "Glow Club"}
    state = database_state({
        "businesses": [{"business_id": BUSINESS, "name": "Glow Clinic"}],
        "promotions": [{**promotion, "promotion_id": 7}, {**promotion, "promotion_id": 8}],
        "memberships": [{**member, "plan_id": 3}, {**member, "plan_id": 4},
                        {**member, "plan_id": 5, "source_url": nameless, "membership_name": None},
                        {**member, "plan_id": 6, "source_url": None}]})
    assert [(r["table"], r["id"], r["reason"]) for r in state["rejected_rows"]] == [
        ("clinic_promotions", 7, "duplicate_promotion_identity"),
        ("clinic_promotions", 8, "duplicate_promotion_identity"),
        ("clinic_memberships", 5, "membership_without_identity"),
        ("clinic_memberships", 6, "membership_without_identity"),
        ("clinic_memberships", 3, "duplicate_membership_identity"),
        ("clinic_memberships", 4, "duplicate_membership_identity")]
    items = [membership_item("Glow Club", 99), membership_item("Glow Plus", 150)]
    review = membership_review(("Glow Club", []), ("Glow Plus", []))
    llm = FakeLLM({PROMO: {"explanation": "x", "promotions": []}, DEALS: {"explanation": "x", "promotions": BOTOX_PAGE[0]},
                   club: {"explanation": "x", "memberships": items}},
                  {PROMO: BOTOX_PAGE[1], DEALS: BOTOX_PAGE[1], club: review, nameless: review})
    scrapes = [scrape(PROMO, BOTOX, "Glow Clinic Botox Promo"), scrape(DEALS, BOTOX, "Glow Clinic Deals"),
               scrape(club, "Glow Club $99 per month\nGlow Plus $150 per month", "Members"),
               scrape(nameless, "Glow Club $99 per month", "Club")]
    plan = plan_for([page(PROMO), page(DEALS), page(club, "membership"), page(nameless, "membership")], scrapes, llm,
                    tmp_path, state=state)
    assert entry_for(plan, source_url=PROMO)["reason"] == "duplicate_promotion_identity"
    assert entry_for(plan, source_url=DEALS)["action"] == "insert"
    assert entry_for(plan, membership_name="Glow Club")["reason"] == "duplicate_membership_identity"
    assert entry_for(plan, membership_name="Glow Plus")["action"] == "insert"
    assert entry_for(plan, source_url=nameless)["reason"] == "membership_without_identity"
    assert plan["rejected_rows"] == state["rejected_rows"]
    json.dumps(plan)


def test_snapshot_tables_and_database_state_from_snapshot(tmp_path):
    tables = snapshot_tables_for_pages([page("https://glow.example/a"), page("https://glow.example/b")])
    assert set(tables) == {"businesses", "promotions", "memberships"}
    with pytest.raises(RuntimeError, match="no_pages"):
        snapshot_tables_for_pages([])
    read_sql = pipeline_db.snapshot_query(tables)
    assert "public.master_business_info" in read_sql and "public.clinic_memberships" in read_sql
    assert "'{1}'::int2[]::bigint[]" in read_sql
    snapshot = {"businesses": [{"business_id": 1, "name": "Glow Clinic"}],
                "promotions": [{"promotion_id": 7, "business_id": 1, "source_url": "https://www.glow.example/promo/"}],
                "memberships": [{"plan_id": 3, "business_id": 1, "source_url": "https://glow.example/m",
                                 "membership_name": " Glow Club "}]}
    state = database_state(snapshot)
    assert state["names"] == NAMES and list(state["promotions"]) == [(1, "glow.example/promo")]
    assert list(state["memberships"]) == [(1, "glow.example/m", "glow club")]
    assert state["rejected_rows"] == [] and not state["conflicting_promotions"]
    duplicate = database_state({**snapshot, "promotions": snapshot["promotions"] * 2})
    assert duplicate["promotions"] == {} and duplicate["conflicting_promotions"] == {(1, "glow.example/promo")}
