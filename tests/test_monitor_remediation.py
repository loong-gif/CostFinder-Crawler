from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

from utils.monitor_capture import capture_urls
from utils.monitor_price_store import atomic_json
from utils.monitor_remediation import read_log, remediate
from utils.state_db import transaction

SITE = "https://slatemedspa.com/vi-peel"
OTHER = "https://ok.test/specials"
START = datetime(2026, 11, 1, 8, 30, tzinfo=timezone.utc)
# 主机 2026-12-08 failed_evidence/73af95f54c0c4feab6dfa755d262ae96.json。
SITE_FAILURE = {"url": SITE, "error": "ego_scrape_failed", "origin_http": {
    "sourceURL": SITE, "url": SITE, "statusCode": 503, "autoupdater": "maintenance"}}
SITE_REASON = "source_http_503_maintenance"


def monitor(errors=(), successes=()):
    return {"total_pages": len(errors) + len(successes), "error": len(errors),
            "page_errors": [row if isinstance(row, dict) else dict(zip(("url", "error"), row)) for row in errors],
            "successful_urls": list(successes)}


def healthy_bulk(n):
    return [f"https://fine{i}.test/specials" for i in range(n)]


def run(root, day, *, errors=(), successes=(), sources=(), health=(), slate_recovered=False, start=START):
    if slate_recovered:
        # 主机 2026-12-11 evidence/86a31ca9bbeb4504b8a14114d2b100d5.json。
        path = "evidence/86a31ca9bbeb4504b8a14114d2b100d5.json"
        captured = "2026-12-11T18:41:36.020202+00:00"
        atomic_json(root / path, {
            "url": SITE, "captured_at": captured,
            "raw_response": {"success": True, "data": {
                "markdown": "![vi-peel-ps-version](https://slatemedspa.com/wp-content/uploads/2021/10/vi-peel-ps-version.jpg \"vi-peel-ps-version\")",
                "metadata": {"sourceURL": SITE, "url": SITE + "/", "statusCode": 200,
                             "title": "Vi Peel® Treatment New Jersey, NJ | Slate Medspa"}}}})
        with transaction(root) as db:
            db.execute("update documents set updated_at = ? where path = ?", (captured, path))
    return remediate(root, reports=[monitor(errors, [*successes, *healthy_bulk(9)])], sources=list(sources),
                     health=list(health), at=start + timedelta(days=day))


def log(root):
    return read_log(root)


def removals(root):
    return json.loads((root / "monitor_removals.json").read_text())["entries"]


def test_site_failure_on_fourteen_distinct_dates_removes_the_source(tmp_path):
    for day in range(13):
        # 同一天的第二次失败不增加天数
        run(tmp_path, day, errors=[SITE_FAILURE])
        summary = run(tmp_path, day, errors=[SITE_FAILURE])
        assert summary["removed"] == []
    assert summary["site_failures"] == [{"url": SITE, "days": 13, "reason": SITE_REASON}]
    summary = run(tmp_path, 13, errors=[SITE_FAILURE])
    assert summary["removed"] == [SITE]
    entry, = removals(tmp_path)
    assert entry == {"url": SITE, "reason": SITE_REASON, "removed_at": (START + timedelta(days=13)).isoformat(),
                     "next_recheck_at": (START + timedelta(days=43)).isoformat()}
    removed, = [row for row in log(tmp_path) if row["action"] == "removed"]
    assert removed["classification"] == "site" and removed["stage"] == "scrape" and len(removed["evidence"]["dates"]) == 14


def test_success_resets_the_site_failure_days(tmp_path):
    start = datetime(2026, 12, 1, 8, 30, tzinfo=timezone.utc)
    for day in range(10):
        run(tmp_path, day, errors=[SITE_FAILURE], start=start)
    run(tmp_path, 10, successes=[SITE], slate_recovered=True, start=start)
    for day in range(11, 24):
        summary = run(tmp_path, day, errors=[SITE_FAILURE], start=start)
    assert summary["removed"] == [] and summary["site_failures"][0]["days"] == 13


def test_infrastructure_fault_blocks_only_evidence_from_the_affected_capture_service(tmp_path):
    summary = run(tmp_path, 0, errors=[SITE_FAILURE])
    assert len(summary["site_failures"]) == 1
    assert summary["infra_faults"] == []
    summary = run(tmp_path, 1, errors=[SITE_FAILURE], health=[{"service": "ocr", "error": "HTTP 503"}])
    assert {row["days"] for row in summary["site_failures"]} == {2}
    assert summary["infra_faults"] == [{"service": "ocr", "error": "HTTP 503"}]
    faults = [row for row in log(tmp_path) if row["action"] == "infra_fault"]
    assert len(faults) == 1 and faults[-1]["classification"] == "infra" and faults[-1]["url"] is None


def test_small_hourly_run_does_not_turn_content_rejections_into_infrastructure_faults(tmp_path):
    # 2026-11-23 22:41 PT 的小时重试只抓到 3 页，三种内容拒绝各占 1/3，被当成基础设施故障
    pages = [f"https://page{i}.test/specials" for i in range(3)]
    reasons = ["ambiguous_unit_price_context", "breakpoint_coverage_incomplete", "price_or_discount_words"]
    sources = [{"url": url, "status": "retryable", "review": [{"reason": reason}]} for url, reason in zip(pages, reasons)]
    summary = remediate(tmp_path, reports=[monitor((), pages)], sources=sources, health=[], at=START)
    assert summary["infra_faults"] == []
    # 两页同一种内容拒绝也是页面内容的问题，不是基础设施故障
    same = [{"url": url, "status": "retryable", "review": [{"reason": "price_or_discount_words"}]} for url in pages[:2]]
    summary = remediate(tmp_path, reports=[monitor((), pages)], sources=same, health=[],
                        at=START + timedelta(hours=1))
    assert summary["infra_faults"] == []
    # 一页抓取失败也只是 1 页，不足以判定为基础设施故障
    summary = remediate(tmp_path, reports=[monitor([(pages[0], "ego_scrape_failed")], pages[1:])], sources=[],
                        health=[], at=START + timedelta(days=1))
    assert summary["infra_faults"] == []


def test_site_failure_history_survives_inconclusive_capture(tmp_path):
    run(tmp_path, 0, errors=[SITE_FAILURE])
    summary = run(tmp_path, 1, errors=[(SITE, "ego_scrape_failed")])
    assert summary["site_failures"] == [{"url": SITE, "days": 1, "reason": SITE_REASON}]
    summary = run(tmp_path, 2, errors=[SITE_FAILURE])
    assert summary["site_failures"] == [{"url": SITE, "days": 2, "reason": SITE_REASON}]


def test_credentials_rejected_is_an_infrastructure_fault(tmp_path):
    rejected = [{"url": OTHER, "status": "retryable", "review": [{"reason": "extraction_credentials_rejected"}]}]
    summary = run(tmp_path, 0, successes=[OTHER], sources=rejected)
    assert summary["infra_faults"] == [{"reason": "extraction_credentials_rejected", "count": 1, "total": 10}]
    assert summary["awaiting_human"] == []


def remove(root, at):
    atomic_json(root / "monitor_removals.json", {"schema_version": 1, "entries": [
        {"url": SITE, "reason": SITE_REASON, "removed_at": at.isoformat(),
         "next_recheck_at": (at + timedelta(days=30)).isoformat()}]})


def configured(root):
    return {"schema_version": 1, "monitors": {"daily_01": {"targets": [{"urls": [SITE, OTHER]}]}}}


def test_capture_excludes_removed_sources_until_their_recheck_is_due(tmp_path):
    remove(tmp_path, START)
    config = configured(tmp_path)
    # Firecrawl 判定两页都有变化，移出监控的来源仍不抓
    changes = {url: {"change_type": "firecrawl_changed", "check_id": "c1"} for url in (SITE, OTHER)}
    selected = capture_urls(tmp_path, config, {SITE}, changes, retry_only=False, capture_all=False, started=START)
    assert SITE not in selected and OTHER in selected
    due = capture_urls(tmp_path, config, set(), {}, retry_only=False, capture_all=False,
                       started=START + timedelta(days=30))
    assert SITE in due
    atomic_json(tmp_path / "failed_evidence/1.json", {"url": SITE, "captured_at": START.isoformat(), "error": "x"})
    assert capture_urls(tmp_path, config, set(), {}, retry_only=True, capture_all=False, started=START) == set()


def test_failed_recheck_waits_thirty_more_days_and_a_successful_one_restores(tmp_path):
    start = datetime(2026, 10, 11, 8, 30, tzinfo=timezone.utc)
    remove(tmp_path, start)
    summary = run(tmp_path, 30, errors=[SITE_FAILURE], start=start)
    assert summary["recheck_failed"] == [SITE] and summary["site_failures"] == []
    assert removals(tmp_path)[0]["next_recheck_at"] == (start + timedelta(days=60)).isoformat()
    # 流水线原因的失败不说明站点状态：名单不变，下一次运行再复查
    run(tmp_path, 60, errors=[(SITE, "ego_scrape_failed")], start=start)
    assert removals(tmp_path)[0]["next_recheck_at"] == (start + timedelta(days=60)).isoformat()
    summary = run(tmp_path, 61, successes=[SITE], slate_recovered=True, start=start)
    assert summary["restored"] == [SITE] and removals(tmp_path) == []
    assert [row["action"] for row in log(tmp_path)] == ["recheck_failed", "restored"]


def test_infrastructure_fault_leaves_a_due_recheck_in_place(tmp_path):
    remove(tmp_path, START)
    summary = run(tmp_path, 30, errors=[SITE_FAILURE], health=[{"service": "firecrawl", "error": "HTTP 503"}])
    assert summary["recheck_failed"] == []
    assert removals(tmp_path)[0]["next_recheck_at"] == (START + timedelta(days=30)).isoformat()


def review_row(*reasons, url=OTHER):
    return {"url": url, "status": "review", "plan_path": "sync/e1/plan.json",
            "review": [{"reason": reason} for reason in reasons]}


def test_human_review_is_archived_once_per_source_and_reason_until_the_outcome_changes(tmp_path):
    summary = run(tmp_path, 0, successes=[OTHER], sources=[review_row("ambiguous_offer_match", "KeyError")])
    assert summary["awaiting_human"] == [{"url": OTHER, "reasons": ["ambiguous_offer_match"]}]
    assert run(tmp_path, 1, successes=[OTHER], sources=[review_row("ambiguous_offer_match")])["awaiting_human"] == []
    changed = run(tmp_path, 2, successes=[OTHER], sources=[review_row("source_redirect_requires_review")])
    assert changed["awaiting_human"] == [{"url": OTHER, "reasons": ["source_redirect_requires_review"]}]
    resolved = run(tmp_path, 3, successes=[OTHER], sources=[{"url": OTHER, "status": "pending_sql"}])
    assert resolved["resolved"] == [OTHER]
    assert run(tmp_path, 4, successes=[OTHER], sources=[{"url": OTHER, "status": "completed"}])["resolved"] == []
    awaiting = [row for row in log(tmp_path) if row["action"] == "awaiting_human"]
    assert [row["reason"] for row in awaiting] == ["ambiguous_offer_match", "source_redirect_requires_review"]
    assert awaiting[0]["classification"] == "human_review" and awaiting[0]["evidence"] == {"plan": "sync/e1/plan.json"}


def test_review_not_recaptured_in_this_run_and_other_review_reasons_are_not_archived(tmp_path):
    summary = run(tmp_path, 0, sources=[review_row("protected_row_or_cascade"), review_row("KeyError", url=SITE)],
                  successes=[SITE])
    assert summary["awaiting_human"] == []
    summary = run(tmp_path, 1, successes=[OTHER], sources=[review_row("protected_row_or_cascade")])
    assert summary["awaiting_human"] == [{"url": OTHER, "reasons": ["protected_row_or_cascade"]}]
