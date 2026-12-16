from datetime import datetime
import json

from scripts.notify_monitor_run import daily_notice, read_sql_receipts
from utils.monitor_daily_summary import classifications, daily_summary, historical_render_failure, sql_counts
from utils.monitor_retry_policy import retry_attempts, retry_progress, stalled_retries
from utils.run_notification import alert_reasons
from utils.state_db import transaction

DEPLOYMENT = "2026-12-13T00:36:46.771208+00:00"
GEMINI = "https://generativelanguage.googleapis.com/v1beta/decisions"
GEMINI_IMAGE = "https://generativelanguage.googleapis.com/v1beta/models/gemini-4-hydrogen:generateContent"
ICONIQUE = "https://iconiquemedspa.com/shop/promotions"
BLUE_SPA = "https://bluespa.com/promotions"
TOPANGA = "https://topangabeauty.com/specials"

# 以下是监控主机 records 中对应报告的节选。
REPORT_4300 = {
    "recorded_at": "2026-12-12T01:12:14.581392+00:00", "run_type": "failure_retry",
    "sources": [
        {"url": "https://renewedmedicalhealth.com/", "status": "retryable",
         "review": [{"reason": "page_not_accessible"}]},
        {"url": "https://theskincentermd.com/about-us/specials-packages", "status": "retryable",
         "review": [{"reason": "extraction_rate_limited", "service": GEMINI}]},
    ],
    "paused_retries": [
        {"url": BLUE_SPA, "retry_stage": "processing", "first_failed_at": "2026-12-10T11:10:26.663059+00:00",
         "last_failed_at": "2026-12-11T13:51:35.542179+00:00"},
        {"url": TOPANGA, "retry_stage": "processing", "first_failed_at": "2026-12-11T21:13:14.134289+00:00",
         "last_failed_at": "2026-12-11T23:16:21.651553+00:00"},
        {"url": ICONIQUE, "retry_stage": "processing", "first_failed_at": "2026-12-06T07:10:29.938928+00:00",
         "last_failed_at": "2026-12-11T14:55:05.561285+00:00"},
    ],
}
REPORT_4447 = {
    "generated_at": "2026-12-13T01:03:31.648830+00:00",
    "recorded_at": "2026-12-13T01:03:32.565504+00:00", "run_type": "failure_retry",
    "monitors": [{"successful_urls": [ICONIQUE]}],
    "sources": [
        {"url": ICONIQUE, "status": "retryable", "review": [
            {"reason": "breakpoint_coverage_incomplete"}, {"reason": "inaccessible_empty_or_unresolved_evidence"},
            {"reason": "image_capture_incomplete"},
        ]},
        {"url": "https://www.nakedmd.com/collections/new-client-offer", "status": "retryable",
         "review": [{"reason": "ConnectionError", "service": GEMINI_IMAGE}]},
    ],
}
REPORT_4458 = {
    "recorded_at": "2026-12-13T02:24:59.382571+00:00", "run_type": "full_monitor", "task": "data_quality",
    "monitors": [{"page_errors": [{"url": "https://drhifu.com/product/meso-facial-promo-", "error": "ego_scrape_failed"}]}],
}
REPORT_4643 = {
    "recorded_at": "2026-12-14T13:02:53.002933+00:00", "run_type": "failure_retry",
    "stalled_retries": ["agelessmedicalspa.com/specials", "aromedspa.com/first-visit"],
    "sources": [
        {"url": ICONIQUE, "status": "retryable", "review": [
            {"reason": "extraction_rate_limited", "step": "image", "service": GEMINI_IMAGE, "http_status": 429},
            {"reason": "breakpoint_coverage_incomplete"},
        ]},
        {"url": "https://collective-ep.com/products/dry-skin-bundle", "status": "retryable",
         "review": [{"reason": "extraction_rate_limited", "service": GEMINI}]},
    ],
}

ICON_SQL = "20261212T105535902422Z_eb20c47084f9ed2d688288a70aa6f045bca75ee6b77bef41e3433b31b3e9b6ef.sql"
TOPANGA_SQL = "20261212T234427332689Z_f588e61fe031d1c0a329cab142102f3099e518fe06fdf08cb7b9c6a2b3429ad3.sql"
BLUE_SQL = "20261212T234738186350Z_d4f260d28846d63a96290dad3583940df7e0b340c481b842e1a5cd75ab20998d.sql"
AVESTA_SQL = "20261212T234950132264Z_1ac99554c1149cff472c2047202a09b5aac472761c57dd8ac659f61ead8226b2.sql"
PENDING = "/home/loong/costfinder_monitor/state/pending_sql/"
REPORT_4337 = {
    "recorded_at": "2026-12-12T10:58:24.345359+00:00", "run_type": "failure_retry",
    "sources": [{"url": "https://icondermatology.com/specials", "status": "retryable",
                 "sql_paths": [PENDING + ICON_SQL]}],
}
REPORT_4401 = {
    "recorded_at": "2026-12-12T23:51:34.168735+00:00", "run_type": "failure_retry",
    "sources": [
        {"url": TOPANGA, "status": "retryable", "sql_paths": [PENDING + TOPANGA_SQL]},
        {"url": BLUE_SPA, "status": "pending_sql", "sql_paths": [PENDING + BLUE_SQL]},
        {"url": "https://avestamedspa.com/promotions", "status": "pending_sql", "sql_paths": [PENDING + AVESTA_SQL]},
    ],
}


def test_reports_group_deduplicated_sources_and_split_by_deployment():
    renewed = REPORT_4300["sources"][0]
    # 报告 4300 对应的原始 browser.json。
    item = historical_render_failure(f"429 Client Error: Too Many Requests for url: {GEMINI}")
    old = {**REPORT_4300, "sources": [{**renewed, "historical_failures": [item]}, REPORT_4300["sources"][1]]}
    summary = daily_summary([REPORT_4643, REPORT_4458, REPORT_4447, old], deployment=DEPLOYMENT)
    assert "新增程序缺陷 1 次、1 个来源（部署前 1 次/1 个来源，部署后 0 次/0 个来源）" in summary
    assert "实际任务 数据质量审计 1 轮，失败重试 3 轮" in summary
    assert "外部服务故障 5 次、5 个来源（部署前 2 次/2 个来源，部署后 3 次/3 个来源）" in summary
    assert "gemini-decision (generativelanguage.googleapis.com) 涉及 2 轮" in summary
    assert "gemini-image (generativelanguage.googleapis.com) 涉及 1 轮" in summary
    assert "正常保护与延期 4 次、1 个来源" in summary
    assert "真实网站故障 无" in summary and "ego_scrape_failed" in summary
    assert "历史积压 3 项、3 个来源（抓取 0，处理 3）" in summary
    assert "已恢复问题 0 个来源" in summary


def test_legacy_missed_recaptures_do_not_alert_and_shared_gemini_failures_group():
    assert alert_reasons(REPORT_4643) == ["gemini-decision", "gemini-image"]


def test_site_failure_requires_source_document_evidence():
    # 主机 failed_evidence/3bf8e0cb34b5493ea1177a64b77f5877.json 的末次抓取。
    url = "https://soko-skin.com/memberships"
    capture = {"url": url, "error": "firecrawl_empty_markdown", "failed_attempts": [
        {"raw_response": {"success": True, "data": {"markdown": "", "metadata": {
            "sourceURL": url, "url": "https://www.soko-skin.com/memberships", "statusCode": 404,
            "title": "Squarespace - Website Expired",
        }}}},
    ]}
    assert list(classifications("scrape", capture, {capture["error"]}, {})) == [("site", "source_http_404")]


def test_retry_summary_distinguishes_waiting_from_attempted_failures():
    ageless = "https://agelessmedicalspa.com/specials"
    previous = retry_progress(capture_due=[], capture_reports=[], processing_due=[ICONIQUE],
                              processing_results=REPORT_4447["sources"])
    current = retry_progress(capture_due=[ageless], capture_reports=[], processing_due=[ICONIQUE],
                             processing_results=REPORT_4643["sources"])
    attempts = retry_attempts(previous, current, configured_urls=[ageless, ICONIQUE])
    report = {**REPORT_4643, "retry_progress": current, "retry_attempts": attempts,
              "stalled_retries": stalled_retries(previous, current)}
    assert "重抓连续两轮逾期" in alert_reasons(report)
    summary = daily_summary([report])
    assert "未轮到 1 项，已推进 0 项，实际失败 1 项，连续实际失败 1 个来源" in summary


def test_daily_notice_excludes_report_4447_whose_run_started_before_cutoff(tmp_path):
    # 报告 4447 的运行 4537 在 08:41 开始，记录在 09:03 写入。
    with transaction(tmp_path) as db:
        db.execute("insert into runs(id,task,command,started_at) values (4537,'failure_retry',?,?)",
                   ("run_monitor_price_sync.py --retry-transient-only", "2026-12-13T00:41:02.315829+00:00"))
        # 4537 的 StartLux 决策失败由备用接口接手。
        db.execute("insert into records(run_id,kind,created_at,body) values (4537,'monitor_upstream_result',?,?)",
                   (REPORT_4447["recorded_at"], json.dumps({"upstream": "startlux", "stage": "processing",
                    "reason": "HTTPError", "http_status": 500, "succeeded": False})))
        db.executemany("insert into records(run_id,kind,subject,created_at,body) values (?,'monitor_report',?,?,?)",
                       [(run_id, report["run_type"], report["recorded_at"], json.dumps(report))
                        for run_id, report in ((None, REPORT_4401), (4537, REPORT_4447))])
    summary = daily_notice(tmp_path, "2026-12-13T01:05:04.347828+00:00")
    assert "【CostFinder 监控每日摘要】1 轮，生成 SQL 3 份" in summary
    assert "统计范围 2026-12-12 09:00:00 至 2026-12-13 09:00:00 前（北京时间）" in summary
    assert "最新报告记录 2026-12-13 07:51:34" in summary
    assert "等待回执 3 份" in summary
    assert "startlux" not in summary
    later = daily_notice(tmp_path, "2026-12-13T02:24:59.382571+00:00")
    assert "startlux (api.bamboonode.dev) 涉及 1 轮" in later and "HTTP 500 1" in later


def test_reports_use_real_sql_receipts_and_require_processing_success(tmp_path):
    report_set = [REPORT_4300, REPORT_4337, REPORT_4401]
    # pending_sql_status 4358、4399、4400、4403 的文件、状态与写入时间。
    receipts = [
        (4358, ICON_SQL, "rejected", "2026-12-12T14:41:41.334559+00:00",
         'ERROR:  23505: duplicate key value violates unique constraint "idx_promo_offer_active_fingerprint"'),
        (4399, TOPANGA_SQL, "applied", "2026-12-12T23:44:37.055912+00:00", None),
        (4400, BLUE_SQL, "applied", "2026-12-12T23:49:46.525082+00:00", None),
        (4403, AVESTA_SQL, "applied", "2026-12-12T23:54:59.472478+00:00", None),
    ]
    with transaction(tmp_path) as db:
        db.executemany("insert into records(id,kind,subject,created_at,body) values (?,'pending_sql_status',?,?,?)",
                       [(rid, name, at, json.dumps({"status": status, "error": error}))
                        for rid, name, status, at, error in receipts])
        sample = datetime.fromisoformat(REPORT_4401["recorded_at"])
        states = read_sql_receipts(db, json.dumps([ICON_SQL, TOPANGA_SQL, BLUE_SQL, AVESTA_SQL]), sample)
    assert sql_counts(report_set, states) == (4, 2, 1, 1)
    summary = daily_summary(report_set, receipts=states, sampled_at=sample)
    assert "SQL 执行成功 2 份，拒绝 1 份，等待回执 1 份" in summary
    assert "SQL 文件被拒绝 [idx_promo_offer_active_fingerprint]" in summary
    assert "已恢复问题 1 个来源（抓取 0，处理 1）" in summary
    assert "已恢复问题 0 个来源" in daily_summary(report_set)


def test_repeated_expired_skinspirit_sql_is_counted_after_deployment(tmp_path):
    # 4406 和 4463 拒绝报告 4447 和 4472 中的同一分店计划。
    inputs = [
        (4406, "20261213T005040223221Z_f056cb7ed09cc6b59c5c95c793268bbee0945563c5d2bb5f853ce51e5eea3ddb-b1.sql",
         "2026-12-13T00:51:07.801780+00:00", REPORT_4447["recorded_at"]),
        (4463, "20261213T024340107230Z_f056cb7ed09cc6b59c5c95c793268bbee0945563c5d2bb5f853ce51e5eea3ddb-b1.sql",
         "2026-12-13T02:46:15.091618+00:00", "2026-12-13T03:07:32.998137+00:00"),
    ]
    error = ("Failed to run sql query: ERROR:  23514: promotion_rejected:expired_campaign: "
             "https://skinspirit.com/current-specials ended 2026-09-30")
    with transaction(tmp_path) as db:
        db.executemany("insert into records(id,kind,subject,created_at,body) values (?,'pending_sql_status',?,?,?)",
                       [(rid, name, receipt_at, json.dumps({"status": "rejected", "error": error}))
                        for rid, name, receipt_at, _ in inputs])
        sample = datetime.fromisoformat(inputs[-1][-1])
        states = read_sql_receipts(db, json.dumps([item[1] for item in inputs]), sample)
    reports = [{"recorded_at": at, "run_type": "failure_retry", "sources": [
        {"url": "https://www.skinspirit.com/current-specials", "status": "pending_sql", "sql_paths": [PENDING + name]},
    ]} for _, name, _, at in inputs]
    summary = daily_summary(reports, deployment=DEPLOYMENT, receipts=states)
    assert "新增程序缺陷 2 次、1 个来源（部署前 0 次/0 个来源，部署后 2 次/1 个来源）" in summary
    assert "部署后同来源复发 1 次" in summary
