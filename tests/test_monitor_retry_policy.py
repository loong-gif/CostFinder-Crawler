import os
from datetime import datetime

from test_monitor_daily_summary import GEMINI_IMAGE, REPORT_4447, REPORT_4643
from utils.monitor_daily_summary import backlog_line
from utils import db_rejection
from utils.monitor_changes import CHANGED
from utils.monitor_event_queue import retry_failed_scrape_urls
from utils.monitor_price_retry import RetryLimits
from utils.monitor_price_store import atomic_json
from utils.monitor_price_writer_plan import normalize_source_url
from utils.monitor_retry_policy import retry_attempts, retry_progress, retry_upstream, stalled_retries
from utils.monitor_sql_rejections import is_write_conflict
from utils.monitor_upstream_results import STARTLUX_URL, collect_results, permit_call, record_firecrawl_success
from utils.run_records import start_run
from utils.service_endpoints import CPA_URL


CURE = "https://thecuremedspa.com/collections/packages"
ICON = "https://icondermatology.com/specials"
AGELESS = "https://agelessmedicalspa.com/specials"
PEACH = "https://peachskinlaser.com/tox-new-client-offer"
GOOGLE_DECISIONS = "https://generativelanguage.googleapis.com/v1beta/decisions"


def test_report_4447_write_conflicts_hold_on_old_deployment_and_old_firecrawl_decision(tmp_path):
    limits = RetryLimits(tmp_path)
    # 两条暂停记录及 thecuremedspa 的存量写入回执缺少 blocked_version。
    for url, reason, first, last, count in (
        (CURE, "duplicate_operation", "2026-12-06T07:38:22.247465+00:00", "2026-12-12T03:52:49.809849+00:00", 7),
        (ICON, "idx_promo_offer_active_fingerprint", "2026-11-28T09:07:22.207346+00:00",
         "2026-12-12T14:41:49.390730+00:00", 6),
    ):
        limits.state["processing"][normalize_source_url(url)] = {
            "url": url, "last_reason": reason, "first_failed_at": first, "last_failed_at": last,
            "consecutive_failures": count,
        }
    old_check = {"change_type": CHANGED, "check_id": "01a220c2-5289-77c6-a83a-dbdd78cd5346",
                 "finished_at": "2026-11-28T06:06:38.815000+00:00"}
    for url in (CURE, ICON):
        block = limits.write_block(url)
        assert not limits.write_block_released(block, old_check, deployment="2026-12-11T06:20:13.640476+00:00")
        assert limits.write_block_released(block, deployment="2026-12-13T00:36:46.771208+00:00")
    assert limits.due_recaptures({}, set(), datetime.fromisoformat("2026-12-13T01:03:31.648830+00:00")) == []
    report = {**REPORT_4447, "paused_retries": limits.paused_sources()}
    assert "历史积压 2 项" in backlog_line(report, datetime.fromisoformat(report["recorded_at"]))


def test_concurrent_success_cannot_clear_failure_in_either_order(tmp_path):
    for order in ((True, False), (False, True)):
        limits = RetryLimits(tmp_path / str(order[0]))
        started = datetime.now().astimezone()
        failed = datetime.now().astimezone()
        finished = datetime.now().astimezone()
        for success in order:
            limits.record_upstream_result("gemini-image", at=finished if success else failed,
                                          started_at=started, succeeded=success)
        assert "retry_at" in limits.upstream_retries()["gemini-image"]


def test_shared_probe_and_firecrawl_recovery(tmp_path):
    limits = RetryLimits(tmp_path)
    run_id = start_run(tmp_path, "failure_retry", "run_monitor_price_sync.py --retry-transient-only")
    at = datetime.fromisoformat(REPORT_4447["recorded_at"])
    limits.record_upstream_result("startlux", at=at, succeeded=False)
    assert not permit_call(tmp_path, run_id, "startlux", at, [])
    due = datetime.fromisoformat(limits.upstream_retries()["startlux"]["retry_at"])
    assert permit_call(tmp_path, run_id, "startlux", due, [])
    assert not permit_call(tmp_path, run_id, "startlux", due, [])
    assert permit_call(tmp_path, run_id, "gemini-decision", due, [])
    limits.record_upstream_result("firecrawl", at=at, succeeded=False)
    with collect_results(capture=True) as calls:
        record_firecrawl_success(REPORT_4643["recorded_at"])
    limits.record_call_results(calls, stage="scrape")
    assert "retry_at" not in RetryLimits(tmp_path).upstream_retries()["firecrawl"]


def test_icon_23505_from_pending_sql_journal_is_a_write_conflict():
    error = ('Failed to run sql query: ERROR:  23505: duplicate key value violates unique constraint '
             '"idx_promo_offer_active_fingerprint"\n'
             'DETAIL:  Key (offer_fingerprint)=(9367dbf8badab87dd956ec3e57dcb1bf579bad99) already exists.\n'
             'CONTEXT:  SQL statement "update public.promo_offer_master set is_active = true where id = v_offer_1"\n'
             'PL/pgSQL function inline_code_block line 50 at SQL statement\n')
    assert is_write_conflict(db_rejection.parse(error))


def test_real_google_capture_failures_share_one_recovery_probe_and_back_off(tmp_path):
    failures = (
        (PEACH, "2026-12-12T15:44:01.305446+00:00", "extraction_rate_limited"),
        (PEACH, "2026-12-12T16:42:01.514995+00:00", "extraction_quota_exhausted"),
        (PEACH, "2026-12-12T17:42:17.307631+00:00", "extraction_quota_exhausted"),
        (AGELESS, "2026-12-12T21:42:02.397086+00:00", "extraction_quota_exhausted"),
    )
    for index, (url, at, reason) in enumerate(failures):
        atomic_json(tmp_path / "failed_evidence" / f"{index}.json",
                    {"url": url, "captured_at": at, "error": reason,
                     "failed_attempts": [{"failure": {"reason": reason, "service": GOOGLE_DECISIONS}}]})
    config = {"monitors": {"daily_01": {"targets": [{"urls": [AGELESS, PEACH]}]}}}
    due = set()
    # Gemini Decision 退避期间，配置了 CPA 时只允许最早失败的来源试探一次。
    selected = retry_failed_scrape_urls(tmp_path, config, at=datetime.fromisoformat("2026-12-12T22:41:00+00:00"),
                                        due=due)
    expected = {PEACH} if os.getenv("CPA_API_KEY", "").strip() else set()
    assert selected == expected
    assert due == {AGELESS, PEACH}
    after = datetime.fromisoformat("2026-12-12T23:51:34.112054+00:00")
    assert retry_failed_scrape_urls(tmp_path, config, at=after) == {PEACH}
    assert retry_upstream("extraction_rate_limited", GOOGLE_DECISIONS, stage="processing") == "gemini-decision"
    assert retry_upstream("HTTPError", GOOGLE_DECISIONS, stage="scrape") == "gemini-decision"
    limits = RetryLimits(tmp_path)
    limits.record_upstream_result("gemini-decision", at=datetime.fromisoformat(failures[-1][1]), succeeded=False)
    # 4401 的处理阶段仍报告同一上游的配额故障。
    limits.record_upstream_result("gemini-decision", at=after, succeeded=False)
    assert retry_failed_scrape_urls(tmp_path, config, at=datetime.fromisoformat("2026-12-13T01:03:31.648830+00:00")) == expected


def test_report_4643_image_failure_survives_the_content_guard_and_recovers_independently(tmp_path):
    source = REPORT_4643["sources"][0]
    image, guard = source["review"]
    limits = RetryLimits(tmp_path)
    limits.failed("processing", source["url"], guard["reason"], details=source["review"])
    row = limits.get("processing", source["url"])
    failed_at = datetime.fromisoformat(row["last_failed_at"])
    assert row["last_reason"] == guard["reason"]
    assert limits.upstreams("processing", source["url"]) == {"gemini-image"}
    assert retry_upstream(image["reason"], GEMINI_IMAGE, stage="processing", step="extract") == "gemini-text"
    assert retry_upstream(image["reason"], STARTLUX_URL, stage="processing") == "startlux"
    assert retry_upstream(image["reason"], f"{CPA_URL}/v1/chat/completions", stage="processing") == "cpa"
    for other in ("gemini-decision", "gemini-text", "startlux", "cpa"):
        limits.record_upstream_result(other, at=failed_at, succeeded=True)
    assert "retry_at" in limits.upstream_retries()["gemini-image"]


def test_report_4643_legacy_rate_limit_recovers_image_service_from_corresponding_diagnostic(tmp_path):
    source = REPORT_4643["sources"][0]
    image, guard = source["review"]
    path = tmp_path / "sync" / "4643" / "plan.json"
    atomic_json(path, {"prepared_at": REPORT_4643["recorded_at"], "review": [
        {key: image[key] for key in ("reason", "step")}, guard]})
    atomic_json(path.with_name("image_failure.json"), image)
    limits = RetryLimits(tmp_path)
    limits.state["processing"][normalize_source_url(source["url"])] = {
        "url": source["url"], "last_reason": image["reason"], "last_failed_at": REPORT_4643["recorded_at"],
        "upstream": "decision-model", "consecutive_failures": 1,
    }
    limits.identify_event_upstream({"url": source["url"], "event_id": "4643", "plan_path": str(path)})
    row = limits.get("processing", source["url"])
    assert (row["service"], row["step"]) == (GEMINI_IMAGE, "image")
    assert set(limits.upstream_retries()) == {"gemini-image"}


def test_progress_with_rows_from_reports_4401_and_4447_keeps_unselected_sources_waiting():
    conejovalley = "https://conejovalleymedspa.com/specials"
    skinspirit = "https://www.skinspirit.com/current-specials"
    previous = retry_progress(capture_due=[conejovalley, AGELESS], capture_reports=[{"successful_urls": [conejovalley]}],
                              processing_due=[conejovalley, skinspirit], processing_results=[
                                  {"url": conejovalley, "status": "retryable",
                                   "review": [{"reason": "extraction_quota_exhausted"}]},
                              ])
    current = retry_progress(capture_due=[AGELESS, skinspirit], capture_reports=[{"successful_urls": [skinspirit]}],
                             processing_due=[conejovalley, skinspirit], processing_results=[
                                 {"url": skinspirit, "status": "pending_sql"},
                             ])
    assert current == {"scrape": {normalize_source_url(AGELESS): "waiting", normalize_source_url(skinspirit): "progressed"},
                       "processing": {normalize_source_url(conejovalley): "waiting",
                                      normalize_source_url(skinspirit): "progressed"}}
    assert stalled_retries(previous, current) == {"scrape": [], "processing": []}
    assert retry_attempts(previous, current, configured_urls=[AGELESS, conejovalley, skinspirit]) == {
        "scrape": {}, "processing": {normalize_source_url(conejovalley): "failed"},
    }
