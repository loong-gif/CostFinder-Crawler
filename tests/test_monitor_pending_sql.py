from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from monitor_price_writer_support import plan_for
from utils.monitor_event_selection import select_events
from utils.monitor_pending_sql import REJECTION_KIND, render_pending, settle
from utils.monitor_price_retry import RetryLimits
from utils.monitor_price_store import atomic_json, read_json
from utils.monitor_price_writer import render_with_digest
from utils.monitor_price_writer_plan import normalize_source_url
from utils.pending_sql import list_pending, mark_applied, mark_rejected, pending_dir, read_header, write_pending
from utils.state_db import add_record


def ready_plan(**changes):
    plan = {**plan_for(), "event_id": "evt1", "image_policy": {"version": 1, "depends_on_images": False},
            "prepared_at": datetime.now(timezone.utc).isoformat()}
    plan.update(changes)
    return plan


def test_ready_plan_is_written_as_a_pending_sql_file_with_digest_and_summary(tmp_path):
    receipt = render_pending(ready_plan(), {}, tmp_path)
    assert receipt["status"] == "pending_sql" and receipt["plan_id"] == "evt1"
    [path] = [Path(p) for p in receipt["sql_paths"]]
    assert path.parent == pending_dir(tmp_path) and path.name.endswith("_evt1.sql") and path.name[:8].isdigit()
    header = read_header(path)
    digest = render_with_digest(ready_plan(), {})[1]
    # 文件头的 plan sha256 是 SQL 正文哈希：规划时间不同、正文相同的计划得到同一个值
    assert header[0] == "plan evt1" and header[1] == f"plan sha256 {digest}"
    assert any(line.startswith("source_url:") for line in header) and any(line.startswith("operations:") for line in header)
    assert "do $pipeline$" in path.read_text()


def test_each_chain_branch_is_its_own_pending_file_and_the_event_completes_when_all_are_applied(tmp_path):
    from utils.monitor_source_binding import combine_branch_plans

    evidence_path = str(tmp_path / "sync/evt1/evidence.json")
    first = ready_plan(evidence_path=evidence_path)
    second = deepcopy(ready_plan(evidence_path=evidence_path))
    second["source"]["business_id"] = 8
    for group in ("promotions", "offers", "services"):
        for row in second["before"][group]:
            row["business_id"] = 8
    combined = combine_branch_plans("https://clinic.example/specials", [first, second])
    receipt = render_pending(combined, {}, tmp_path)
    assert receipt["status"] == "pending_sql"
    first_path, second_path = [Path(p) for p in receipt["sql_paths"]]
    assert first_path.name.endswith("_evt1-b1.sql") and second_path.name.endswith("_evt1-b2.sql")
    assert [Path(p).read_text().count("do $pipeline$") for p in receipt["sql_paths"]] == [1, 1]
    assert "business_ids: [7]" in read_header(first_path) and "business_ids: [8]" in read_header(second_path)
    mark_applied(first_path)
    assert settle(receipt, tmp_path) == "pending_sql"
    mark_applied(second_path)
    assert settle(receipt, tmp_path) == "completed"


def test_one_blocked_branch_holds_back_the_whole_page(tmp_path):
    from utils.monitor_source_binding import combine_branch_plans

    evidence_path = str(tmp_path / "sync/evt1/evidence.json")
    stale = ready_plan(evidence_path=evidence_path,
                       prepared_at=(datetime.now(timezone.utc) - timedelta(hours=25)).isoformat())
    combined = combine_branch_plans("https://clinic.example/specials", [stale, ready_plan(evidence_path=evidence_path)])
    assert render_pending(combined, {}, tmp_path)["category"] == "evidence_expired"
    assert not pending_dir(tmp_path).exists()


def test_policy_gates_return_review_without_a_file(tmp_path):
    expired = ready_plan(prepared_at=(datetime.now(timezone.utc) - timedelta(hours=25)).isoformat())
    assert render_pending(expired, {}, tmp_path) == {"status": "review", "category": "evidence_expired"}
    assert not pending_dir(tmp_path).exists()


def test_old_write_switch_in_the_control_file_no_longer_holds_pending_sql(tmp_path):
    # 写入只生成待执行 SQL，由 MCP 执行把关；服务器上遗留的 write_enabled=false 不再拦截
    atomic_json(tmp_path / "price_sync_control.json", {"write_enabled": False})
    assert render_pending(ready_plan(), {}, tmp_path)["status"] == "pending_sql"


def test_writer_rejection_is_a_review_category_and_leaves_no_file(tmp_path):
    plan = ready_plan()
    plan["operations"][0]["values"] = {"unexpected": 1}
    receipt = render_pending(plan, {}, tmp_path)
    assert receipt.pop("location").startswith("utils/monitor_price_writer_plan.py:")
    assert receipt == {"status": "review", "category": "invalid_fields"}
    receipt = render_pending(ready_plan(), {"offer_ids": [20]}, tmp_path)
    assert receipt.pop("location").startswith("utils/monitor_price_writer_plan.py:")
    assert receipt == {"status": "review", "category": "protected_row_or_cascade"}
    assert not pending_dir(tmp_path).exists()


def refuse(root, plan, digest, monkeypatch):
    """当前部署版本下记录一条被数据库拒绝过的正文。"""
    monkeypatch.setattr("utils.deployed_version.DEPLOYED_AT_PATH", root / "DEPLOYED_AT")
    (root / "DEPLOYED_AT").write_text("2026-11-26T00:00:00+00:00\n")
    add_record(root, REJECTION_KIND, [{"deployed_at": "2026-11-26T00:00:00+00:00", "business_id": 7,
               "sql_sha256": digest, "guard": "stale_plan", "scope": "file", "offer_key": None, "offer_id": None}],
               subject=normalize_source_url(plan["source"]["url"]))


def test_a_body_the_database_refused_is_not_written_again(tmp_path, monkeypatch):
    plan = ready_plan()
    refuse(tmp_path, plan, render_with_digest(plan, {})[1], monkeypatch)
    replanned = ready_plan(prepared_at=(datetime.now(timezone.utc) - timedelta(hours=1)).isoformat())
    assert render_pending(replanned, {}, tmp_path) == {"status": "retryable", "category": "rejected_plan_repeated"}
    assert not pending_dir(tmp_path).exists()
    # 部署新版本后记录失效
    (tmp_path / "DEPLOYED_AT").write_text("2026-11-27T00:00:00+00:00\n")
    assert render_pending(replanned, {}, tmp_path)["status"] == "pending_sql"


def test_a_refused_branch_is_held_back_while_the_others_are_written(tmp_path, monkeypatch):
    from utils.monitor_source_binding import combine_branch_plans

    evidence_path = str(tmp_path / "sync/evt1/evidence.json")
    first = ready_plan(evidence_path=evidence_path)
    second = deepcopy(first)
    second["source"]["business_id"] = 8
    for group in ("promotions", "offers", "services"):
        for row in second["before"][group]:
            row["business_id"] = 8
    combined = combine_branch_plans("https://clinic.example/specials", [first, second])
    refuse(tmp_path, combined, render_with_digest(second, {})[1], monkeypatch)
    receipt = render_pending(combined, {}, tmp_path)
    [path] = [Path(p) for p in receipt["sql_paths"]]
    assert path.name.endswith("_evt1-b1.sql") and receipt["blocked_branches"] == [8]
    assert settle(receipt, tmp_path) == "pending_sql"
    mark_applied(path)
    assert settle(receipt, tmp_path) == "retryable"


def test_a_rejected_file_waits_for_the_other_files_before_the_receipt_settles(tmp_path):
    receipt = {"sql_paths": [str(write_pending(tmp_path, name, "0" * 64, {}, "select 1;\n")) for name in ("a", "b")]}
    mark_rejected(Path(receipt["sql_paths"][0]), "stale_before")
    assert settle(receipt, tmp_path) == "pending_sql"
    mark_applied(Path(receipt["sql_paths"][1]))
    assert settle(receipt, tmp_path) == "retryable"


def test_a_retryable_event_with_a_receipt_is_settled_and_waits_while_its_file_is_queued(tmp_path):
    receipt = render_pending(ready_plan(), {}, tmp_path)
    path = tmp_path / "events/evt1.json"
    atomic_json(path, {"event_id": "evt1", "status": "retryable", "retry_reason": "image_capture_incomplete",
                       "url": "https://clinic.example/specials", "created_at": "1", "receipt": receipt,
                       "text_receipt": receipt})

    def select():
        return select_events(tmp_path, RetryLimits(tmp_path), retryable_only=True, configured_urls=None, probes=set())[1]

    assert select() == []
    mark_applied(Path(receipt["sql_paths"][0]))
    assert select() == [path]
    event = read_json(path)
    assert event["status"] == "retryable" and event["retry_reason"] == "image_capture_incomplete"
    assert "receipt" not in event and event["text_receipt"] == receipt


def test_settle_follows_the_file_through_pending_applied_and_missing(tmp_path):
    receipt = render_pending(ready_plan(), {}, tmp_path)
    assert settle(receipt, tmp_path) == "pending_sql"
    [path] = [Path(p) for p in receipt["sql_paths"]]
    moved = mark_applied(path)
    assert moved == pending_dir(tmp_path) / "applied" / path.name and moved.is_file() and not path.exists()
    assert settle(receipt, tmp_path) == "completed"
    moved.unlink()
    assert settle(receipt, tmp_path) == "retryable"
    # 拆文件之前写下的回执只有 sql_path
    assert settle({"sql_path": str(path)}, tmp_path) == "retryable"


def test_listing_covers_flat_files_and_command_output_directories(tmp_path):
    directory = pending_dir(tmp_path)
    flat = write_pending(tmp_path, "plan_a", "0" * 64, {"k": 1}, "select 1;\n")
    nested = directory / "20261102T000000Z" / "apply.sql"
    nested.parent.mkdir(parents=True)
    nested.write_text("-- deactivate-expired apply\nselect 1;\n")
    listed = {path: header for path, header in list_pending(directory)}
    assert set(listed) == {flat, nested}
    assert listed[nested] == ["deactivate-expired apply"] and "k: 1" in listed[flat]
    moved = mark_applied(nested)
    assert moved == directory / "applied" / "20261102T000000Z" / "apply.sql" and moved.is_file()
    assert [p for p, _ in list_pending(directory)] == [flat]


def test_invalid_plan_id_is_rejected(tmp_path):
    with pytest.raises(ValueError):
        write_pending(tmp_path, "../escape", "0" * 64, {}, "select 1;\n")
