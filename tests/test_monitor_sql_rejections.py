"""数据库拒绝过的监控写入：记录、按部署版本失效、失败计数，以及重新规划时不再原样提交。"""
from __future__ import annotations

import json
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from monitor_price_writer_support import insert_plan, plan_for
from scripts import run_monitor_price_sync as runner
from scripts import state_retention
from utils import state_docs
from utils import state_retention as retention_rules
from utils.monitor_event_selection import select_events
from utils.monitor_pending_sql import recorded_rejections, render_pending
from utils.monitor_price_retry import RetryLimits
from utils.monitor_price_store import atomic_json, read_json
from utils.pending_sql import mark_applied, mark_rejected, read_header
from utils.state_db import all_records

URL = "https://clinic.example/specials"


def database_error(message: str) -> str:
    """pending-sql 保存的错误原文：Supabase MCP 的返回。"""
    return json.dumps({"error": {"name": "HttpException", "message": "Failed to run sql query: ERROR:  " + message}})


# 已有 offer 20 违反 CHECK；新建 offer（计划内 -1）的 item 被触发器拒绝；证据过期不属内容拒绝
EXISTING_OFFER = database_error(
    '23514: new row for relation "promo_offer_master" violates check constraint "chk_promo_has_discount"\n'
    'CONTEXT:  SQL statement "update public.promo_offer_master set is_active = true where id = 20"\n'
    "PL/pgSQL function inline_code_block line 212 at SQL statement\n")
NEW_OFFER = database_error(
    "23514: item_rejected:price_or_discount_words: offer 19780 item 15% off\n"
    "CONTEXT:  PL/pgSQL function fn_guard_offer_item() line 10 at RAISE\n"
    'SQL statement "insert into public.promo_offer_items (offer_item_id, item_name, service_id, delivered_units, '
    "unit_price, offer_id) values (v_item_1, '15% off', NULL, NULL, NULL, v_offer_1)\"\n"
    "PL/pgSQL function inline_code_block line 49 at SQL statement\n")
EXPIRED = database_error("P0001: evidence_expired: captured 2026-11-24T00:00:00+00:00\n"
                         "CONTEXT:  PL/pgSQL function inline_code_block line 3 at RAISE\n")


@pytest.fixture(autouse=True)
def deployed(tmp_path, monkeypatch):
    path = tmp_path / "DEPLOYED_AT"
    path.write_text("2026-11-26T00:00:00+00:00\n")
    monkeypatch.setattr("utils.deployed_version.DEPLOYED_AT_PATH", path)
    return path


def ready_plan(build=plan_for):
    return {**build(), "event_id": "evt1", "image_policy": {"version": 1, "depends_on_images": False},
            "prepared_at": datetime.now(timezone.utc).isoformat()}


def submitted(root, event_id="evt1", plan=None, created_at="1"):
    """一个已生成待执行 SQL 的事件，返回 (事件路径, SQL 路径)。"""
    plan = plan or ready_plan()
    plan_path = root / "sync" / event_id / "plan.json"
    atomic_json(plan_path, plan)
    receipt = render_pending(plan, {}, root)
    path = root / "events" / f"{event_id}.json"
    atomic_json(path, {"event_id": event_id, "status": receipt["status"], "url": URL, "created_at": created_at,
                       "plan_path": str(plan_path), "receipt": receipt})
    return path, Path(receipt["sql_paths"][0])


def select(root):
    return select_events(root, RetryLimits(root), retryable_only=False, configured_urls=None, probes=set())[1]


def failures(root):
    return RetryLimits(root).get("processing", URL).get("consecutive_failures", 0)


def test_content_rejection_is_recorded_and_the_event_is_replanned(tmp_path):
    path, sql = submitted(tmp_path)
    digest = read_header(sql)[1].removeprefix("plan sha256 ")
    mark_rejected(sql, EXISTING_OFFER)
    assert select(tmp_path) == [path]
    event = read_json(path)
    assert event["status"] == "retryable" and event["retry_reason"] == "pending_sql_rejected"
    assert event["db_rejected"] is True and "receipt" not in event
    assert recorded_rejections(tmp_path, URL) == [
        {"deployed_at": "2026-11-26T00:00:00+00:00", "business_id": 7, "sql_sha256": digest,
         "guard": "chk_promo_has_discount", "scope": "offer", "offer_key": "facial 100", "offer_id": 20}]
    assert failures(tmp_path) == 1
    # 同一条拒绝只结算一次
    select(tmp_path)
    assert failures(tmp_path) == 1 and len(all_records(tmp_path, "pending_sql_rejection")) == 1


def test_existing_offer_rejection_records_the_quote_in_the_write(tmp_path):
    plan = ready_plan()
    plan["operations"][0]["values"]["offer_raw_text"] = "Facial $80"
    _, sql = submitted(tmp_path, plan=plan)
    mark_rejected(sql, EXISTING_OFFER)
    select(tmp_path)
    [entry] = recorded_rejections(tmp_path, URL)
    assert (entry["offer_key"], entry["offer_id"]) == ("facial 80", 20)


def test_rejections_accumulate_and_expire_with_a_new_deployment(tmp_path, deployed):
    _, first = submitted(tmp_path)
    mark_rejected(first, EXISTING_OFFER)
    select(tmp_path)
    _, second = submitted(tmp_path, "evt2", ready_plan(insert_plan), created_at="2")
    mark_rejected(second, NEW_OFFER)
    select(tmp_path)
    entries = recorded_rejections(tmp_path, URL)
    assert [(entry["offer_key"], entry["offer_id"]) for entry in entries] == [("facial 100", 20), ("facial 50", None)]
    deployed.write_text("2026-11-27T00:00:00+00:00\n")
    assert recorded_rejections(tmp_path, URL) == []
    assert render_pending(ready_plan(), {}, tmp_path)["status"] == "pending_sql"


def test_records_survive_when_the_rejected_event_is_superseded(tmp_path):
    path, sql = submitted(tmp_path)
    event = read_json(path)
    atomic_json(path, {**event, "status": "retryable"})
    atomic_json(tmp_path / "events/evt2.json", {"event_id": "evt2", "status": "pending", "url": URL, "created_at": "2"})
    # 文件仍在队列时旧事件被取代，拒绝发生在其后
    select(tmp_path)
    assert read_json(path)["status"] == "superseded"
    mark_rejected(sql, EXISTING_OFFER)
    select(tmp_path)
    assert read_json(path)["status"] == "superseded" and "receipt" not in read_json(path)
    assert [entry["offer_id"] for entry in recorded_rejections(tmp_path, URL)] == [20]
    assert failures(tmp_path) == 0


def test_retention_keeps_the_plan_of_a_superseded_event_still_holding_its_receipt(tmp_path, monkeypatch):
    # 生产上的顺序：事件被取代时回执未结算，8 天后保留清理照常运行，下一轮按回执结算仍要读取 plan.json
    root = tmp_path / "state"
    path, sql = submitted(root)
    atomic_json(path, {**read_json(path), "status": "superseded"})
    mark_rejected(sql, EXISTING_OFFER)
    later = time.time() + 8 * 86400
    monkeypatch.setattr(retention_rules, "time", SimpleNamespace(time=lambda: later))
    monkeypatch.setattr("sys.argv", ["state-retention", "--base", str(tmp_path), "--apply"])
    assert state_retention.main() == 0
    select(root)
    assert "receipt" not in read_json(path)
    assert [entry["offer_id"] for entry in recorded_rejections(root, URL)] == [20]


def test_superseded_event_with_pruned_plan_settles_without_a_rejection_record(tmp_path):
    path, sql = submitted(tmp_path)
    event = read_json(path)
    atomic_json(path, {**event, "status": "superseded"})
    mark_rejected(sql, EXISTING_OFFER)
    state_docs.delete(Path(event["plan_path"]))

    assert select(tmp_path) == []
    assert read_json(path)["status"] == "superseded" and "receipt" not in read_json(path)
    assert recorded_rejections(tmp_path, URL) == [] and failures(tmp_path) == 0


def test_rejected_sql_from_a_replaced_plan_settles_without_a_rejection_record(tmp_path):
    path, sql = submitted(tmp_path)
    event = read_json(path)
    plan_path = Path(event["plan_path"])
    prepared_at = datetime.fromisoformat(read_json(plan_path)["prepared_at"]) + timedelta(seconds=1)
    atomic_json(path, {**event, "status": "retryable", "retry_reason": "image_capture_incomplete"})
    atomic_json(plan_path, {"status": "review", "source": {"url": URL}, "operations": [],
                            "prepared_at": prepared_at.isoformat()})
    mark_rejected(sql, EXISTING_OFFER)

    assert select(tmp_path) == [path]
    assert read_json(path)["status"] == "retryable" and "receipt" not in read_json(path)
    assert recorded_rejections(tmp_path, URL) == [] and failures(tmp_path) == 0


def test_expired_evidence_is_replanned_without_a_record(tmp_path):
    path, sql = submitted(tmp_path)
    mark_rejected(sql, EXPIRED)
    select(tmp_path)
    event = read_json(path)
    assert event["status"] == "retryable" and event["retry_reason"] == "pending_sql_missing"
    assert recorded_rejections(tmp_path, URL) == [] and failures(tmp_path) == 0


def test_resubmitting_the_same_body_is_blocked_and_failures_accumulate_to_the_pause(tmp_path, monkeypatch):
    path = tmp_path / "events/evt1.json"
    plan_path = tmp_path / "sync/evt1/plan.json"
    atomic_json(path, {"event_id": "evt1", "status": "pending", "url": URL, "created_at": "1",
                       "plan_path": str(plan_path)})

    def prepare(*args):
        plan = ready_plan()
        atomic_json(plan_path, plan)
        return plan

    monkeypatch.setattr(runner, "prepare_event", prepare)
    [row] = runner.process_events(tmp_path, {})["sources"]
    mark_rejected(Path(row["sql_paths"][0]), EXISTING_OFFER)
    [row] = runner.process_events(tmp_path, {})["sources"]
    assert row["category"] == "rejected_plan_repeated" and failures(tmp_path) == 2
    runner.process_events(tmp_path, {})
    assert failures(tmp_path) == 3 and RetryLimits(tmp_path).paused("processing", URL)
    assert read_json(path)["retry_reason"] == "rejected_plan_repeated"
    assert all_records(tmp_path, "dispatch_request") == []


def test_failures_are_cleared_only_after_the_replacement_sql_is_applied(tmp_path, monkeypatch, deployed):
    path, sql = submitted(tmp_path)
    mark_rejected(sql, EXISTING_OFFER)
    select(tmp_path)
    # 部署新版本后重新生成：生成 SQL 不清零，执行成功才清零
    deployed.write_text("2026-11-27T00:00:00+00:00\n")
    monkeypatch.setattr(runner, "prepare_event", lambda *a: ready_plan())
    [row] = runner.process_events(tmp_path, {})["sources"]
    assert row["status"] == "pending_sql" and failures(tmp_path) == 1
    mark_applied(Path(row["sql_paths"][0]))
    assert select(tmp_path) == []
    event = read_json(path)
    assert event["status"] == "completed" and "db_rejected" not in event and failures(tmp_path) == 0


def test_extraction_rejection_stores_the_error_text(tmp_path):
    path, sql = submitted(tmp_path, "evt2", ready_plan(insert_plan))
    mark_rejected(sql, NEW_OFFER)
    select(tmp_path)
    [entry] = recorded_rejections(tmp_path, URL)
    assert entry["guard"] == "item_rejected:price_or_discount_words"
    assert "item_rejected:price_or_discount_words" in entry["error"]
    assert entry["reextract_attempts"] == 0
    from utils.monitor_offer_reextract import prior_errors_for_extract, exclusions_for_plan
    assert prior_errors_for_extract([entry]) == [entry]
    assert exclusions_for_plan([entry]) == []
