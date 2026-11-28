"""发现批次 SQL 自动审阅：空写入可放行，危险写入走人工或拒绝重规划。"""
from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from utils.discovery_sql_review import (
    AUTO_APPLY, HUMAN, REJECT_AND_REPLAN, auto_apply_contents, auto_apply_names, format_decisions,
    parse_discovery_name, peer_queue_files, review_file, review_files,
)
from utils.page_extraction import DECLARE
from utils.pending_sql_apply import read_sql
from utils.pipeline_db import body_digest, do_block
from utils.register_businesses import render_register

NOW = datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc)
BATCH = "20261123T161730139316Z"
# 分片文件名同 extract_pages.write_apply：页面键 sha256 的前 16 位
SHARD = "0123456789abcdef"
OTHER_SHARD = "fedcba9876543210"


def write_sql(directory: Path, name: str, text: str) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    path.write_text(text, encoding="utf-8")
    return path


FRESH_EVIDENCE = (NOW - timedelta(hours=2)).isoformat()


def pages_sql(statements: list[str], writes: dict, *, evidence_at: str | None = FRESH_EVIDENCE) -> str:
    header = (f"extract-pages apply\nplan sha256 {body_digest(statements, DECLARE)}\n"
              f"visibility manifest sha256 {'a' * 64}\nwrites {json.dumps(writes)}")
    return do_block(statements, declare=DECLARE, header=header, evidence_at=evidence_at)


def work_dir(root: Path, name: str) -> Path:
    ref = parse_discovery_name(name)
    return root / "scheduled_discovery" / ref.batch / "plans" / str(ref.cycle) / ref.stage / str(ref.attempt)


def place_plan(root: Path, name: str, sql: str, *, plan: dict | None = None, shard_sql: str | None = None,
               queue: Path | None = None) -> Path:
    """按 discovery_sql.collect_sql 的约定放置：入队名 <批次>_<阶段>_<轮次>_<尝试>_<分片>.sql 对应
    plans/<轮次>/<阶段>/<尝试>/apply/<分片>.sql。"""
    ref = parse_discovery_name(name)
    work = work_dir(root, name)
    (work / "apply").mkdir(parents=True, exist_ok=True)
    (work / "plan.json").write_text(json.dumps(plan or {"summary": {"promotion:rejected": 1}}), encoding="utf-8")
    (work / "apply" / f"{ref.shard}.sql").write_text(sql if shard_sql is None else shard_sql, encoding="utf-8")
    return write_sql(queue or root, name, sql)


def pages_name(cycle: int = 16, attempt: int = 0, shard: str = SHARD, batch: str = BATCH) -> str:
    return f"{batch}_pages_{cycle}_{attempt}_{shard}.sql"


def test_empty_pages_with_matching_plan_are_auto_applied(tmp_path: Path):
    sql = pages_sql([], {})
    path = place_plan(tmp_path, pages_name(), sql)
    decision = review_file(path, state_dirs=[tmp_path], now=NOW)
    assert decision.verdict == AUTO_APPLY
    assert decision.reasons == ("empty_transaction",)
    assert decision.sql_sha256 == read_sql(path)[1]


def test_generated_empty_pages_with_fresh_evidence_check_are_auto_applied(tmp_path: Path):
    sql = pages_sql([], {"promotion:unchanged": 0}, evidence_at=(NOW - timedelta(hours=2)).isoformat())
    path = place_plan(tmp_path, pages_name(), sql)
    assert review_file(path, state_dirs=[tmp_path], now=NOW).verdict == AUTO_APPLY


def test_empty_pages_without_dated_evidence_stay_for_review(tmp_path: Path):
    path = place_plan(tmp_path, pages_name(), pages_sql([], {}, evidence_at=None))
    decision = review_file(path, state_dirs=[tmp_path], now=NOW)
    assert decision.verdict == HUMAN
    assert "evidence_missing" in decision.reasons


def test_expired_evidence_is_rejected_for_replan_not_auto_applied(tmp_path: Path):
    stamp = (NOW - timedelta(hours=25)).isoformat()
    sql = pages_sql(
        ["insert into public.clinic_promotions (business_id, source_url) values (1, 'https://spa.example/specials');"],
        {"promotion:insert": 1}, evidence_at=stamp)
    path = place_plan(tmp_path, pages_name(cycle=0), sql)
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
    first = place_plan(tmp_path, pages_name(), sql)
    second = write_sql(tmp_path, f"20261125T125504134378Z_pages_0_0_{SHARD}.sql", sql)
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
        ("20261125T145502946520Z_registration_20261125T145736030197Z.sql", dentist),
        (pages_name(cycle=15), spring),
        (f"20261118T131654073109Z_pages_3_0_{SHARD}.sql", gift),
        (f"20261125T051748469003Z_offers_0_0_{SHARD}.sql", offers),
        (f"20261125T051748469003Z_offers_0_1_{SHARD}.sql", offers),
        (f"20261125T051748469003Z_offers_0_2_{SHARD}.sql", offers),
        (f"20261125T051748469003Z_offers_0_3_{SHARD}.sql", offers),
    ]
    paths = []
    for name, sql in cases:
        if "_registration_" in name:
            root = tmp_path / "scheduled_discovery" / name.split("_", 1)[0]
            root.mkdir(parents=True, exist_ok=True)
            (root / "registration.sql").write_text(sql, encoding="utf-8")
            paths.append(write_sql(tmp_path, name, sql))
        else:
            paths.append(place_plan(tmp_path, name, sql, plan={}))
    decisions = {item.name: item for item in review_files(paths, state_dirs=[tmp_path], now=NOW)}
    assert all(item.verdict != AUTO_APPLY for item in decisions.values())
    assert decisions[cases[0][0]].verdict == HUMAN
    assert "registration_writes" in decisions[cases[0][0]].reasons
    assert "page_writes" in decisions[cases[1][0]].reasons
    assert "seasonal_or_pricelist_url" in decisions[cases[1][0]].reasons
    assert "seasonal_or_pricelist_url" in decisions[cases[2][0]].reasons
    assert all(decisions[name].verdict == HUMAN for name, _ in cases[3:])


def test_link_creating_services_or_large_unlinks_stay_human(tmp_path: Path):
    statements = [
        "insert into public.clinic_services (business_id, service_name) values (1, 'Botox');",
        "update public.promo_offer_items set service_id = 1 where offer_item_id in (1,2,3,4);",
    ]
    header = (f"link-services apply\nplan sha256 {body_digest(statements)}\n"
              "links 6, unlinks 24, services 1")
    sql = do_block(statements, header=header)
    path = place_plan(tmp_path, f"{BATCH}_link_3_0_aaaaaaaaaaaaaaaa.sql", sql,
                      plan={"summary": {"link": 6, "unlink": 24, "unresolved": 122, "create_and_link": 1, "keep": 3}})
    decision = review_file(path, state_dirs=[tmp_path], now=NOW)
    assert decision.verdict == HUMAN
    assert "creates_clinic_services" in decision.reasons
    assert "unlink_over_threshold" in decision.reasons
    assert "high_unresolved_ratio" in decision.reasons


def test_plan_mismatch_is_rejected_for_replan(tmp_path: Path):
    sql = pages_sql([], {})
    path = place_plan(tmp_path, pages_name(), sql, shard_sql=pages_sql(["null;"], {}))
    decision = review_file(path, state_dirs=[tmp_path], now=NOW)
    assert decision.verdict == REJECT_AND_REPLAN
    assert "plan_digest_mismatch" in decision.reasons


def test_format_and_auto_apply_names(tmp_path: Path):
    sql = pages_sql([], {})
    path = place_plan(tmp_path, pages_name(), sql)
    decisions = review_files([path], state_dirs=[tmp_path], now=NOW)
    text = format_decisions(decisions)
    assert "auto_apply" in text and path.name in text and "summary:" in text
    assert auto_apply_names(decisions) == [path.name]


def test_auto_review_cli_classifies_without_executing(tmp_path: Path, monkeypatch, capsys):
    sql = pages_sql([], {}, evidence_at=datetime.now(timezone.utc).isoformat())
    pending = tmp_path / "pending_sql"
    place_plan(tmp_path, pages_name(), sql, queue=pending)
    monkeypatch.setattr(sys, "argv", [
        "pending-sql", "--dir", str(pending), "--state-dir", str(tmp_path), "--auto-review"])
    from scripts import pending_sql
    assert pending_sql.main() == 0
    output = capsys.readouterr().out
    assert "auto_apply" in output and pages_name() in output
    assert (pending / pages_name()).is_file()


def test_legacy_apply_sql_or_manifest_alone_do_not_match_the_plan(tmp_path: Path):
    """只有与本文件名推出的分片逐字节相同才算对上计划：计划目录旁的 apply.sql 或可见性清单哈希都不算。"""
    sql = pages_sql([], {})
    work = work_dir(tmp_path, pages_name())
    work.mkdir(parents=True)
    (work / "plan.json").write_text(json.dumps({
        "summary": {"promotion:rejected": 2, "promotion:unchanged": 1},
        "visibility_manifest_sha256": "a" * 64,
    }), encoding="utf-8")
    (work / "apply.sql").write_text(sql, encoding="utf-8")
    path = write_sql(tmp_path, pages_name(), sql)
    decision = review_file(path, state_dirs=[tmp_path], now=NOW)
    assert decision.verdict == REJECT_AND_REPLAN
    assert "generated_shard_missing" in decision.reasons


def test_identical_sibling_shard_does_not_stand_in_for_the_own_shard(tmp_path: Path):
    sql = pages_sql([], {})
    path = place_plan(tmp_path, pages_name(), sql, shard_sql=pages_sql(["null;"], {}))
    (work_dir(tmp_path, pages_name()) / "apply" / f"{OTHER_SHARD}.sql").write_text(sql, encoding="utf-8")
    decision = review_file(path, state_dirs=[tmp_path], now=NOW)
    assert decision.verdict == REJECT_AND_REPLAN and "plan_digest_mismatch" in decision.reasons


def test_batch_state_pointing_at_another_shard_is_a_mismatch(tmp_path: Path):
    sql = pages_sql([], {})
    path = place_plan(tmp_path, pages_name(), sql)
    batch = tmp_path / "scheduled_discovery" / BATCH
    other = f"/srv/state/scheduled_discovery/{BATCH}/plans/16/pages/1/apply/{SHARD}.sql"
    (batch / "state.json").write_text(json.dumps({"pending": {pages_name(): other}}), encoding="utf-8")
    decision = review_file(path, state_dirs=[tmp_path], now=NOW)
    assert decision.verdict == REJECT_AND_REPLAN and "batch_state_mapping_mismatch" in decision.reasons
    # 记录的是同一分片（监控主机上的绝对路径）时照常放行
    own = f"/srv/state/scheduled_discovery/{BATCH}/plans/16/pages/0/apply/{SHARD}.sql"
    (batch / "state.json").write_text(json.dumps({"pending": {pages_name(): own}}), encoding="utf-8")
    assert review_file(path, state_dirs=[tmp_path], now=NOW).verdict == AUTO_APPLY


def test_statement_outside_the_generated_block_is_not_auto_applied(tmp_path: Path):
    """生成文件本身也带块外语句时（与分片逐字节相同），整文件不是单个 DO 语句，不能放行。"""
    sql = pages_sql([], {}) + "select 1;\n"
    path = place_plan(tmp_path, pages_name(), sql)
    decision = review_file(path, state_dirs=[tmp_path], now=NOW)
    assert decision.verdict == HUMAN


def test_block_body_other_than_the_generated_empty_shape_is_not_auto_applied(tmp_path: Path):
    """没有 DML、writes 也为空，但块体不是生成器的零写入输出：不认识的形态交给人工。"""
    sql = pages_sql(["null;"], {})
    path = place_plan(tmp_path, pages_name(), sql)
    decision = review_file(path, state_dirs=[tmp_path], now=NOW)
    assert decision.verdict == HUMAN and "not_generated_empty_shape" in decision.reasons


def test_applied_copy_blocks_whatever_its_name(tmp_path: Path):
    sql = pages_sql([], {})
    pending = tmp_path / "pending_sql"
    path = place_plan(tmp_path, pages_name(), sql, queue=pending)
    write_sql(pending / "applied", pages_name(), sql)
    decision = review_files([path], state_dirs=[tmp_path], now=NOW, peer_paths=peer_queue_files([pending]))[0]
    assert decision.verdict == HUMAN and f"duplicate_of_applied:{pages_name()}" in decision.reasons
    (pending / "applied" / pages_name()).rename(pending / "applied" / f"29991231T000000000000Z_pages_0_0_{SHARD}.sql")
    decision = review_files([path], state_dirs=[tmp_path], now=NOW, peer_paths=peer_queue_files([pending]))[0]
    assert decision.verdict == HUMAN
    assert any(reason.startswith("duplicate_of_applied:") for reason in decision.reasons)

    archived = pending / "applied" / "29991231T000000000000Z"
    archived.mkdir()
    (pending / "applied" / f"29991231T000000000000Z_pages_0_0_{SHARD}.sql").rename(archived / "apply.sql")
    decision = review_files([path], state_dirs=[tmp_path], now=NOW, peer_paths=peer_queue_files([pending]))[0]
    assert decision.verdict == HUMAN and "duplicate_of_applied:apply.sql" in decision.reasons


def test_rejected_copy_with_the_same_name_is_not_an_applied_receipt(tmp_path: Path):
    sql = pages_sql([], {})
    pending = tmp_path / "pending_sql"
    path = place_plan(tmp_path, pages_name(), sql, queue=pending)
    write_sql(pending / "rejected", pages_name(), sql)
    decision = review_files([path], state_dirs=[tmp_path], now=NOW, peer_paths=peer_queue_files([pending]))[0]
    assert decision.verdict == AUTO_APPLY


def test_pending_copies_in_two_directories_have_one_deterministic_winner(tmp_path: Path):
    sql = pages_sql([], {})
    first_dir, second_dir = tmp_path / "a_pending", tmp_path / "b_pending"
    first = place_plan(tmp_path, pages_name(), sql, queue=first_dir)
    second = write_sql(second_dir, pages_name(), sql)
    peers = peer_queue_files([first_dir, second_dir])
    for order in ([first, second], [second, first]):
        decisions = {item.path: item for item in review_files(order, state_dirs=[tmp_path], now=NOW, peer_paths=peers)}
        assert decisions[first.resolve()].verdict == AUTO_APPLY
        assert decisions[second.resolve()].verdict == HUMAN


def test_auto_apply_contents_bind_only_the_execution_directory(tmp_path: Path):
    sql = pages_sql([], {})
    execution, other = tmp_path / "pulled", tmp_path / "data_quality"
    place_plan(tmp_path, pages_name(), sql, queue=other)
    decisions = review_files([other / pages_name()], state_dirs=[tmp_path], now=NOW)
    assert decisions[0].verdict == AUTO_APPLY
    # 另一目录里放行的同名文件不能为执行目录里的文件作担保
    assert auto_apply_contents(decisions, execution) == {}
    assert auto_apply_contents(decisions, other) == {(other / pages_name()).resolve(): read_sql(other / pages_name())[1]}
