from __future__ import annotations

import json

from firecrawl_monitor_api_support import MonitorApi
from monitor_health_support import monitor_services  # noqa: F401
from test_monitor_price_retry import setup_event
from scripts import notify_monitor_run
from scripts import run_monitor_price_sync as runner
from utils import firecrawl_monitor
from utils.monitor_changes import load, sync
from utils.monitor_price_store import atomic_json, read_json
from utils.run_notification import report_message
from utils.state_db import add_record

STARTED = "2026-11-07T08:30:00+00:00"
REPORT = {
    "generated_at": "2026-11-07T09:12:00+00:00", "run_type": "full_monitor",
    "monitors": [{"total_pages": 18, "meaningful_events": 2, "error": 1,
                  "page_errors": [{"url": "https://down.test/specials", "error": "firecrawl_empty_markdown"}]}],
    "firecrawl": {"pages": 853, "checks": 18, "changed": 40, "meaningful": 6, "error": 29, "pending": 6},
    "selected_events": 3, "source_status_counts": {"pending_sql": 1, "review": 2},
    "sources": [{"url": "https://a.test/specials", "status": "pending_sql"}],
    "expiry_checks_enqueued": 1, "quality_checks_enqueued": 0, "paused_retries": [],
}


def test_summary_lists_captures_events_pending_sql_and_failed_pages():
    text = report_message(REPORT, started_at=STARTED, exit_code=2)
    assert "【CostFinder 每日监控】2026-11-07 00:30 PT，用时 42 分钟，退出码 2" in text
    assert "Firecrawl 监控：853 页，本轮读取检查 18 次，有变化 40，判定与促销或会员有关 6，抓不到 29" in text
    assert "抓取：18 页，成功 17，失败 1，入队处理 2" in text
    assert "处理 3 个（pending_sql 1，review 2）" in text
    assert "待执行 SQL 1 个，需经 Supabase MCP 执行" in text and "https://a.test/specials" in text
    assert "写入开关" not in text
    assert "https://down.test/specials — firecrawl_empty_markdown" in text


def test_summary_reports_the_day_of_automatic_remediation():
    remediation = {"removed": ["https://gone.test/specials"], "restored": [], "recheck_failed": ["https://r.test/x"],
                   "awaiting_human": [{"url": f"https://h{n}.test/specials", "reasons": ["ambiguous_offer_match"]}
                                      for n in range(3)],
                   "resolved": ["https://fixed.test/specials"],
                   "infra_faults": [{"service": "ocr", "error": "HTTP 503"},
                                    {"reason": "page_not_accessible", "count": 40, "total": 120}],
                   "site_failures": [{"url": "https://b.test/specials", "days": 9, "reason": "ego_scrape_failed"},
                                     {"url": "https://c.test/specials", "days": 2, "reason": "page_not_accessible"}]}
    paused = [{"url": "https://i1.test", "retry_stage": "processing", "last_reason": "image_capture_incomplete",
               "first_failed_at": "2026-11-02T08:00:00+00:00", "last_failed_at": "2026-11-05T08:00:00+00:00"},
              {"url": "https://i2.test", "retry_stage": "processing", "last_reason": "image_capture_incomplete",
               "first_failed_at": "2026-11-06T08:00:00+00:00", "last_failed_at": "2026-11-07T07:30:00+00:00"},
              {"url": "https://n.test", "retry_stage": "scrape", "last_reason": "ConnectionError",
               "first_failed_at": "2026-11-07T08:00:00+00:00", "last_failed_at": "2026-11-07T08:00:00+00:00"},
              {"url": "https://s.test", "retry_stage": "scrape", "last_reason": "ego_scrape_failed",
               "first_failed_at": "2026-11-01T08:00:00+00:00", "last_failed_at": "2026-11-06T08:00:00+00:00"}]
    final = [{"url": "https://f1.test", "reasons": ["no_validated_offers"]},
             {"url": "https://f2.test", "reasons": ["no_validated_offers", "unsupported_price_evidence"]}]
    text = report_message({**REPORT, "remediation": remediation, "paused_retries": paused, "final_rejections": final},
                          started_at=STARTED, exit_code=0)
    assert "自动处理：移出监控 1，恢复监控 0，复查未恢复 1，等待人工决定 3，已解决 1" in text
    assert "等待人工决定（列出 2/3）：" in text
    assert "  · https://h1.test/specials — ambiguous_offer_match" in text and "https://h2.test" not in text
    assert "基础设施故障（不计入来源天数）：ocr 健康检查失败 HTTP 503；page_not_accessible 40/120 页" in text
    assert "站点无法访问：2 个来源在计数，最长 9/14 天" in text
    assert "流水线问题（每日自动重试，不移出监控）：image_capture_incomplete 2 个（最长 5 天，最近失败 11-06），ConnectionError 1 个（最长 0 天，最近失败 11-07）" in text
    assert "页面信息不足、已终结 2 个：no_validated_offers 2，unsupported_price_evidence 1" in text
    assert "暂停小时重试" not in text


def test_summary_without_remediation_has_no_remediation_lines():
    text = report_message(REPORT, started_at=STARTED, exit_code=0)
    assert "自动处理" not in text and "基础设施故障" not in text and "流水线问题" not in text


def run(tmp_path, *, run_type, exit_code, report=None):
    if report is not None:
        add_record(tmp_path, "monitor_report", report, subject=report["run_type"])
    tail = ["line 1", "Traceback (most recent call last):", "KeyError: 'x'"]
    return notify_monitor_run.notice(tmp_path, run_type, STARTED, exit_code, tail)


def test_crash_without_a_fresh_report_sends_the_log_tail(tmp_path):
    stale = {**REPORT, "generated_at": "2026-11-06T09:00:00+00:00"}
    out = run(tmp_path, run_type="full_monitor", exit_code=1, report=stale)
    assert "运行异常终止，退出码 1" in out and "KeyError: 'x'" in out


def test_only_the_run_that_reads_firecrawl_checks_reports_firecrawl_numbers(tmp_path, monkeypatch, monitor_services):
    # 每日监控读取 Firecrawl 检查并报告；小时重试不读取检查，通知里不出现沿用的累计数字
    api = MonitorApi()
    monkeypatch.setattr(firecrawl_monitor, "FIRECRAWL_URL", api.url)
    url = "https://a.test/specials"
    snapshot = {"promotions": [{"promotion_id": 1, "business_id": 1, "source_url": url, "is_active": True}],
                "memberships": [], "offers": [], "items": [], "services": [], "confirmations": [], "audit": [],
                "businesses": [{"business_id": 1, "website": "a.test"}], "service_names": ["Botox", "Others"]}
    monkeypatch.setattr(runner, "database_snapshot", lambda: snapshot)
    sync(tmp_path, {"daily_01": ("promotion", [url])}, prefixes=("daily",))
    api.add_check(load(tmp_path)["buckets"]["daily_01"]["monitor_id"], "2026-11-24 06:01:00+00",
                  [{"url": url, "status": "error"}])
    monkeypatch.setattr("sys.argv", ["sync", "--state-dir", str(tmp_path)])
    runner.main()
    daily = notify_monitor_run.notice(tmp_path, "full_monitor", STARTED, 0, [])
    assert "Firecrawl 监控：1 页，本轮读取检查 1 次，有变化 0，判定与促销或会员有关 0，抓不到 1" in daily
    setup_event(tmp_path)
    event = read_json(tmp_path / "events/1.json")
    atomic_json(tmp_path / "events/1.json", {**event, "status": "retryable"})
    monkeypatch.setattr(runner, "prepare_event", lambda path, *a: {"status": "ready", "operations": [], "review": []})
    monkeypatch.setattr(runner, "render_pending", lambda *a: {"status": "pending_sql", "sql_path": "x.sql"})
    monkeypatch.setattr("sys.argv", ["sync", "--state-dir", str(tmp_path), "--retry-transient-only"])
    runner.main()
    retry = notify_monitor_run.notice(tmp_path, "failure_retry", STARTED, 0, [])
    assert "【CostFinder 失败重试】" in retry and "处理 1 个" in retry
    assert "Firecrawl" not in retry
    api.server.shutdown()


def test_idle_hourly_retry_sends_nothing_and_a_busy_one_is_reported(tmp_path):
    idle = {**REPORT, "run_type": "failure_retry", "monitors": [], "selected_events": 0}
    assert run(tmp_path, run_type="failure_retry", exit_code=0, report=idle) is None
    busy = {**REPORT, "run_type": "failure_retry"}
    assert "【CostFinder 失败重试】" in run(tmp_path, run_type="failure_retry", exit_code=2, report=busy)
