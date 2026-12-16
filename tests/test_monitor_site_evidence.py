from datetime import datetime, timedelta, timezone

from utils.monitor_price_writer_plan import normalize_source_url
from utils.monitor_remediation_policy import (
    advance_sources, infra_faults, run_outcomes, site_failure_reason, site_state,
)

DR_HIFU = "https://drhifu.com/product/meso-facial-promo-"
GEMINI = "https://generativelanguage.googleapis.com/v1beta/decisions"


def test_dr_hifu_firecrawl_service_500_and_ego_block_leave_no_site_decision():
    # 主机 failed_evidence/6e87931e71384889b9bc2956fcdc8cbf.json，取最后一次失败。
    row = {"url": DR_HIFU, "error": "ego_scrape_failed", "failed_attempts": [{
        "error": "ego_scrape_failed", "raw_response": {
            "fast_mode": {"http_status": 500, "body": {"success": False, "code": "SCRAPE_ALL_ENGINES_FAILED"}},
            "ego_error": "blocked_page",
        },
    }]}
    assert site_failure_reason(row) is None
    outcomes = run_outcomes([{"page_errors": [row]}], [])
    assert site_state(outcomes[normalize_source_url(DR_HIFU)], []) == (False, False)
    tracking, removals = {}, {}
    started = datetime(2026, 12, 13, tzinfo=timezone.utc)
    for day in range(14):
        assert advance_sources(tracking, removals, outcomes, [], started + timedelta(days=day)) == []
    assert tracking == removals == {}


def test_soko_skin_empty_markdown_retains_the_source_404():
    # 主机 failed_evidence/3bf8e0cb34b5493ea1177a64b77f5877.json。
    url = "https://soko-skin.com/memberships"
    row = {"url": url, "error": "firecrawl_empty_markdown", "failed_attempts": [{
        "error": "firecrawl_empty_markdown", "raw_response": {"success": True, "data": {"markdown": "",
            "metadata": {"sourceURL": url, "url": "https://www.soko-skin.com/memberships",
                         "statusCode": 404, "title": "Squarespace - Website Expired"}}},
    }]}
    assert site_failure_reason(row) == "source_http_404"
    outcomes = run_outcomes([{"page_errors": [row]}], [])
    assert site_state(outcomes[normalize_source_url(url)], []) == (True, False)


def test_report_4300_requires_a_shared_service_for_rate_limit_alert():
    # 主机监控报告 4300 及同轮 failed_evidence 中的服务字段。
    capture_failure = {"url": "https://cosmetiqmedicine.com/tag/botox-specials-portland-oregon",
                       "error": "extraction_rate_limited",
                       "failures": [{"reason": "extraction_rate_limited", "service": GEMINI}]}
    source = {"url": "https://theskincentermd.com/about-us/specials-packages", "status": "retryable",
              "review": [{"reason": "extraction_rate_limited", "transient": True,
                          "step": "extract", "service": GEMINI}]}
    inaccessible = {"url": "https://renewedmedicalhealth.com/", "status": "retryable",
                    "review": [{"reason": "page_not_accessible", "step": "render"}]}
    report = {"page_errors": [capture_failure], "successful_urls": [inaccessible["url"]]}
    assert infra_faults(run_outcomes([report], [inaccessible]), []) == []
    outcomes = run_outcomes([report], [source, inaccessible])
    assert infra_faults(outcomes, []) == [{"reason": "extraction_rate_limited",
                                          "service_host": "generativelanguage.googleapis.com",
                                          "upstream": "gemini-decision",
                                          "count": 2, "total": 3}]
    assert all(site_failure_reason(row) is None for row in (capture_failure, source, inaccessible))
    assert all(site_state(outcome, []) == (False, False) for outcome in outcomes.values())


def test_report_4447_retains_all_page_reasons_and_an_inconclusive_200():
    # 主机监控报告 4447 与 evidence/74b7b9978d83438a948edc3f09f18e8d.json。
    url = "https://iconiquemedspa.com/shop/promotions"
    source = {"url": url, "status": "retryable", "review": [
        {"reason": "breakpoint_coverage_incomplete", "blocking": True},
        {"reason": "inaccessible_empty_or_unresolved_evidence", "blocking": True},
        {"reason": "image_capture_incomplete", "blocking": True},
    ]}
    gemini_error = {"url": "https://www.nakedmd.com/collections/new-client-offer", "status": "retryable",
                    "review": [{"reason": "ConnectionError", "transient": True, "step": "image",
                                "service": "https://generativelanguage.googleapis.com/v1beta/models/gemini-4-hydrogen:generateContent"}]}
    model_answer = {"url": "https://amoderm.com/special-offers", "status": "retryable",
                    "review": [{"reason": "llm_answer_incomplete", "blocking": True, "step": "extract"}]}
    report = {"successful_urls": [url],
              "visibility": [{"url": url, "visibility_source": "render_at_processing",
                              "accessible": False, "complete": False, "http_status": None}]}
    key = normalize_source_url(url)
    captures = {key: {"raw_response": {"success": True, "data": {
        "markdown": "[(949) 207-7207](tel: (949) 207-7207)\n [Book Now](https://iconiquemedspa.com/shop/promotions/#book-now)",
        "metadata": {"sourceURL": url, "url": url + "/", "statusCode": 200,
                     "title": "Shop Promos for Iconique Medical Aesthetics in Costa Mesa, CA"}}}}}
    outcomes = run_outcomes([report], [source, gemini_error, model_answer], captures)
    assert outcomes[key]["items"] == source["review"]
    assert infra_faults(outcomes, []) == []
    assert all(site_failure_reason(row) is None for row in (source, gemini_error, model_answer))
    assert all(site_state(outcome, []) == (False, False) for outcome in outcomes.values())
