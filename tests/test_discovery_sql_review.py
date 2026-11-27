"""发现批次 SQL 自动审阅：空写入可放行，危险写入走人工或拒绝重规划。"""
from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from utils.discovery_sql_review import (
    AUTO_APPLY, HUMAN, REJECT_AND_REPLAN, auto_apply_names, format_decisions, review_file,
    review_files,
)
from utils.page_extraction import DECLARE
from utils.pipeline_db import body_digest, do_block
from utils.register_businesses import render_register

NOW = datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc)
BATCH = "20261123T161730139316Z"


def write_sql(directory: Path, name: str, text: str) -> Path:
    path = directory / name
    path.write_text(text, encoding="utf-8")
    return path


def pages_sql(statements: list[str], writes: dict, *, evidence_at: str | None = None) -> str:
    header = (f"extract-pages apply\nplan sha256 {body_digest(statements, DECLARE)}\n"
              f"visibility manifest sha256 {'a' * 64}\nwrites {json.dumps(writes)}")
    return do_block(statements, declare=DECLARE, header=header, evidence_at=evidence_at)


def place_plan(root: Path, name: str, sql: str, *, cycle: int = 16, attempt: int = 0,
               stage: str = "pages", plan: dict | None = None) -> Path:
    work = root / "scheduled_discovery" / BATCH / "plans" / str(cycle) / stage / str(attempt)
    (work / "apply").mkdir(parents=True)
    (work / "plan.json").write_text(json.dumps(plan or {"summary": {"promotion:rejected": 1}}), encoding="utf-8")
    (work / "apply" / "page.sql").write_text(sql, encoding="utf-8")
    return write_sql(root, name, sql)


def test_empty_pages_with_matching_plan_are_auto_applied(tmp_path: Path):
    sql = pages_sql([], {})
    path = place_plan(tmp_path, f"{BATCH}_pages_16_0.sql", sql)
    decision = review_file(path, state_dirs=[tmp_path], now=NOW)
    assert decision.verdict == AUTO_APPLY
    assert decision.reasons == ("empty_transaction",)


def test_expired_evidence_is_rejected_for_replan_not_auto_applied(tmp_path: Path):
    stamp = (NOW - timedelta(hours=25)).isoformat()
    sql = pages_sql(
        ["insert into public.clinic_promotions (business_id, source_url) values (1, 'https://spa.example/specials');"],
        {"promotion:insert": 1}, evidence_at=stamp)
    path = place_plan(tmp_path, f"{BATCH}_pages_0_0.sql", sql, cycle=0)
    decision = review_file(path, state_dirs=[tmp_path], now=NOW)
    assert decision.verdict == REJECT_AND_REPLAN
    assert "evidence_expired" in decision.reasons
    assert "page_writes" in decision.reasons


def test_registration_insert_is_never_auto_applied(tmp_path: Path):
    actions = {"insert": [{"name": "Aesthetic Smiles of New Jersey", "address": "1 Main", "city": "Morristown",
                           "review_count": 10, "score": 5.0, "category": "Cosmetic dentist",
                           "website": "https://dentist.example/", "google_place_id": "ChIJdentist"}],
               "promote": [], "link": [], "refresh": []}
    sql = render_register(actions)
    batch = tmp_path / "scheduled_discovery" / "20261125T145502946520Z"
    batch.mkdir(parents=True)
    (batch / "registration.sql").write_text(sql, encoding="utf-8")
    (batch / "registration.json").write_text(json.dumps({"pending": True}), encoding="utf-8")
    path = write_sql(tmp_path, "20261125T145502946520Z_registration_20261125T145736030197Z.sql", sql)
    decision = review_file(path, state_dirs=[tmp_path], now=NOW)
    assert decision.verdict == HUMAN
    assert "registration_writes" in decision.reasons


def test_duplicate_second_file_is_held_for_human(tmp_path: Path):
    sql = pages_sql([], {})
    first = place_plan(tmp_path, f"{BATCH}_pages_16_0.sql", sql)
    second = write_sql(tmp_path, "20261125T125504134378Z_pages_0_0.sql", sql)
    decisions = review_files([first, second], state_dirs=[tmp_path], now=NOW)
    assert decisions[0].verdict == AUTO_APPLY
    assert decisions[1].verdict == HUMAN
    assert any(reason.startswith("duplicate_of:") for reason in decisions[1].reasons)


def test_review_rejected_cases_from_20261125_are_not_auto_applied(tmp_path: Path):
    """11-25 人工拒绝的 7 个文件：牙医诊所、过期春季页、模型改写价格等，不得自动通过。"""
    dentist = render_register(
        {"insert": [{"name": "Aesthetic Smiles of New Jersey", "address": "1 Main", "city": "Morristown",
                     "review_count": 1, "score": 5.0, "category": "Cosmetic dentist",
                     "website": "https://smiles.example/", "google_place_id": "ChIJsmiles"}],
         "promote": [], "link": [], "refresh": []})
    spring = pages_sql(
        ["insert into public.clinic_promotions (business_id, source_url, is_active) "
         "values (1, 'https://sparetreatcary.com/spring-2024', true);"],
        {"promotion:update": 1}, evidence_at=(NOW - timedelta(hours=2)).isoformat())
    gift = pages_sql(
        ["insert into public.clinic_promotions (business_id, source_url) "
         "values (1, 'https://biorevivespa.com/pages/black-friday-deals');"],
        {"promotion:insert": 1}, evidence_at=(NOW - timedelta(hours=2)).isoformat())
    offers = do_block(
        ["insert into public.promo_offer_master (business_id, offer_raw_text, discount_price) "
         "values (1, 'Botox from $230', 230);"],
        header=f"extract-offers apply\nplan sha256 {body_digest(['insert into public.promo_offer_master (business_id, offer_raw_text, discount_price) values (1, ''Botox from $230'', 230);'])}\nsources 1")
    cases = [
        ("20261125T145502946520Z_registration_20261125T145736030197Z.sql", dentist, 0, "registration"),
        (f"{BATCH}_pages_15_0.sql", spring, 15, "pages"),
        ("20261118T131654073109Z_pages_3_0.sql", gift, 3, "pages"),
        ("20261125T051748469003Z_offers_0_0.sql", offers, 0, "offers"),
        ("20261125T051748469003Z_offers_0_1.sql", offers, 0, "offers"),
        ("20261125T051748469003Z_offers_0_2.sql", offers, 0, "offers"),
        ("20261125T051748469003Z_offers_0_3.sql", offers, 0, "offers"),
    ]
    paths = []
    for name, sql, cycle, stage in cases:
        batch = name.split("_", 1)[0]
        work = tmp_path / "scheduled_discovery" / batch / "plans" / str(cycle) / stage / "0"
        work.mkdir(parents=True, exist_ok=True)
        if stage == "registration":
            root = tmp_path / "scheduled_discovery" / batch
            root.mkdir(parents=True, exist_ok=True)
            (root / "registration.sql").write_text(sql, encoding="utf-8")
        else:
            (work / "apply").mkdir(exist_ok=True)
            (work / "plan.json").write_text("{}", encoding="utf-8")
            (work / "apply" / "page.sql").write_text(sql, encoding="utf-8")
        paths.append(write_sql(tmp_path, name, sql))
    decisions = {item.name: item for item in review_files(paths, state_dirs=[tmp_path], now=NOW)}
    assert all(item.verdict != AUTO_APPLY for item in decisions.values())
    assert decisions[cases[0][0]].verdict == HUMAN
    assert "registration_writes" in decisions[cases[0][0]].reasons
    assert "page_writes" in decisions[cases[1][0]].reasons
    assert "seasonal_or_pricelist_url" in decisions[cases[1][0]].reasons
    assert "seasonal_or_pricelist_url" in decisions[cases[2][0]].reasons
    assert all(decisions[name].verdict == HUMAN for name, *_ in cases[3:])


def test_link_creating_services_or_large_unlinks_stay_human(tmp_path: Path):
    statements = [
        "insert into public.clinic_services (business_id, service_name) values (1, 'Botox');",
        "update public.promo_offer_items set service_id = 1 where offer_item_id in (1,2,3,4);",
    ]
    header = (f"link-services apply\nplan sha256 {body_digest(statements)}\n"
              "links 6, unlinks 24, services 1")
    sql = do_block(statements, header=header)
    path = place_plan(tmp_path, f"{BATCH}_link_3_0_naked.md.sql".replace(".md", "aaaa"), sql,
                      cycle=3, stage="link", plan={"summary": {"link": 6, "unlink": 24, "unresolved": 122,
                                                              "create_and_link": 1, "keep": 3}})
    # filename must match pattern; rewrite
    path = write_sql(tmp_path, f"{BATCH}_link_3_0_aaaaaaaaaaaaaaaa.sql", sql)
    work = tmp_path / "scheduled_discovery" / BATCH / "plans" / "3" / "link" / "0"
    (work / "apply" / "page.sql").write_text(sql, encoding="utf-8")
    (work / "plan.json").write_text(json.dumps(
        {"summary": {"link": 6, "unlink": 24, "unresolved": 122, "create_and_link": 1, "keep": 3}}),
        encoding="utf-8")
    decision = review_file(path, state_dirs=[tmp_path], now=NOW)
    assert decision.verdict == HUMAN
    assert "creates_clinic_services" in decision.reasons
    assert "unlink_over_threshold" in decision.reasons
    assert "high_unresolved_ratio" in decision.reasons


def test_plan_mismatch_is_rejected_for_replan(tmp_path: Path):
    sql = pages_sql([], {})
    path = place_plan(tmp_path, f"{BATCH}_pages_16_0.sql", sql)
    other = pages_sql(["null;"], {})
    work = tmp_path / "scheduled_discovery" / BATCH / "plans" / "16" / "pages" / "0" / "apply" / "page.sql"
    work.write_text(other, encoding="utf-8")
    decision = review_file(path, state_dirs=[tmp_path], now=NOW)
    assert decision.verdict == REJECT_AND_REPLAN
    assert "plan_digest_mismatch" in decision.reasons


def test_format_and_auto_apply_names(tmp_path: Path):
    sql = pages_sql([], {})
    path = place_plan(tmp_path, f"{BATCH}_pages_16_0.sql", sql)
    decisions = review_files([path], state_dirs=[tmp_path], now=NOW)
    text = format_decisions(decisions)
    assert "auto_apply" in text and path.name in text and "summary:" in text
    assert auto_apply_names(decisions) == [path.name]


def test_auto_review_cli_classifies_without_executing(tmp_path: Path, monkeypatch, capsys):
    sql = pages_sql([], {})
    pending = tmp_path / "pending_sql"
    pending.mkdir()
    place_plan(tmp_path, f"{BATCH}_pages_16_0.sql", sql)
    (pending / f"{BATCH}_pages_16_0.sql").write_text(sql, encoding="utf-8")
    monkeypatch.setattr(sys, "argv", [
        "pending-sql", "--dir", str(pending), "--state-dir", str(tmp_path), "--auto-review"])
    from scripts import pending_sql
    assert pending_sql.main() == 0
    output = capsys.readouterr().out
    assert "auto_apply" in output and f"{BATCH}_pages_16_0.sql" in output
    assert (pending / f"{BATCH}_pages_16_0.sql").is_file()


def test_empty_pages_match_apply_sql_beside_the_plan(tmp_path: Path):
    sql = pages_sql([], {})
    work = tmp_path / "scheduled_discovery" / BATCH / "plans" / "16" / "pages" / "0"
    work.mkdir(parents=True)
    manifest = "b" * 64
    # 复用 pages_sql 的清单哈希不方便改：直接把 apply.sql 写成与待执行文件相同
    text = sql
    (work / "plan.json").write_text(json.dumps({
        "summary": {"promotion:rejected": 2, "promotion:unchanged": 1},
        "visibility_manifest_sha256": "a" * 64,
    }), encoding="utf-8")
    (work / "apply.sql").write_text(text, encoding="utf-8")
    path = write_sql(tmp_path, f"{BATCH}_pages_16_0.sql", text)
    decision = review_file(path, state_dirs=[tmp_path], now=NOW)
    assert decision.verdict == AUTO_APPLY
