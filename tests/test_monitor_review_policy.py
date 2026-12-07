"""监控事件只在证据无法判定时进入审查；其余重试、重新抓取或排除（用户裁定 2026-10-15、2026-11-07）。"""
from __future__ import annotations

import errno
import json
from datetime import datetime, timedelta, timezone

import pytest
import requests

import scripts.run_monitor_price_sync as runner
from utils.llm_http_clients import LLMAnswerIncomplete, LLMAnswerNotJson
from utils.monitor_price_retry import RetryLimits
from utils.monitor_price_store import atomic_json, read_json
from utils.monitor_price_writer_plan import WriterError
from utils.monitor_rendered_checks import confirmed_not_found
from utils.monitor_review_policy import event_status, failure_item, gate_status, unexpected
from utils.monitor_source_binding import bind_source, not_found_plan

URL = "https://a.test/specials"
SNAPSHOT = {"promotions": [], "offers": [], "items": [], "services": [], "terms": [], "memberships": [],
            "businesses": [{"business_id": 1, "website": "a.test"}], "service_names": ["Botox", "Others"]}


def event(tmp_path, event_id="1", url=URL):
    artifact = tmp_path / "evidence" / f"{event_id}.json"
    atomic_json(artifact, {"url": url, "captured_at": datetime.now(timezone.utc).isoformat(), "markdown": "Botox $12"})
    path = tmp_path / "events" / f"{event_id}.json"
    atomic_json(path, {"event_id": event_id, "status": "pending", "url": url, "artifact_path": str(artifact),
                       "created_at": datetime.now(timezone.utc).isoformat()})
    return path


@pytest.mark.parametrize("review,expected", [
    ([{"reason": "inaccessible_empty_or_unresolved_evidence", "blocking": True}], ("retryable", True)),
    ([{"reason": "unsupported_price_evidence", "blocking": False}], ("retryable", True)),
    ([{"reason": "unsupported_price_evidence", "blocking": False},
      {"reason": "ambiguous_offer_match", "blocking": False}], ("review", False)),
    ([{"reason": "protected_row_or_cascade", "blocking": True}], ("review", False)),
    ([{"reason": "SSLError", "transient": True}], ("retryable", False)),
    ([{"reason": "source_business_missing"}], ("excluded", False)),
    ([{"reason": "KeyError"}], ("retryable", False)),
])
def test_only_undecidable_reasons_reach_review(review, expected):
    assert event_status({"status": "review", "review": review}) == expected


@pytest.mark.parametrize("category,expected", [
    ("protected_row_or_cascade", ("review", False)), ("image_writes_disabled", ("review", False)),
    ("evidence_expired", ("retryable", True)), ("invalid_fields", ("retryable", False)),
])
def test_only_review_categories_stop_a_write_for_a_human(category, expected):
    assert gate_status(category) == expected


@pytest.mark.parametrize("item,expected", [
    ({"reason": "KeyError"}, True), ({"reason": "invalid_fields", "step": "write"}, True),
    ({"reason": "KeyError", "blocking": False}, False), ({"reason": "SSLError", "transient": True}, False),
    ({"reason": "page_not_accessible"}, False), ({"reason": "source_business_missing"}, False),
    ({"reason": "ambiguous_offer_match"}, False),
])
def test_unexpected_items_are_code_errors_only(item, expected):
    assert unexpected(item) is expected


def test_blocked_or_empty_page_keeps_live_rows_and_is_recaptured(tmp_path, monkeypatch):
    path = event(tmp_path)
    monkeypatch.setattr(runner, "render_page", lambda url, *a, **k: {"accessible": True, "final_url": url})
    monkeypatch.setattr(runner, "extract_evidence", lambda *a: {"url": URL, "accessible": True, "markdown": "", "offers": []})
    snapshot = {**SNAPSHOT, "promotions": [{"promotion_id": 3, "business_id": 1, "source_url": URL, "is_active": True}]}
    plan = runner.prepare_event(path, snapshot, {}, tmp_path)
    assert plan["operations"] == [] and plan["review"][-1]["reason"] == "inaccessible_empty_or_unresolved_evidence"
    saved = read_json(path)
    assert saved["status"] == "retryable" and saved["retry_reason"] == "fresh_scrape_required"
    assert saved["fresh_evidence_after"]


def test_network_errors_such_as_ssl_failures_are_retried(tmp_path, monkeypatch):
    path = event(tmp_path)
    monkeypatch.setattr(runner, "render_page", lambda url, *a, **k: {"accessible": True, "final_url": url})
    def fail(*args):
        raise requests.exceptions.SSLError("certificate verify failed")
    monkeypatch.setattr(runner, "extract_evidence", fail)
    runner.prepare_event(path, SNAPSHOT, {}, tmp_path)
    assert read_json(path)["status"] == "retryable"


def test_paused_source_stays_retryable_and_is_not_queued_for_review(tmp_path, monkeypatch):
    path = event(tmp_path)
    monkeypatch.setattr(runner, "render_page", lambda *a, **k: {"accessible": False})
    for _ in range(4):
        report = runner.process_events(tmp_path, SNAPSHOT)
    assert RetryLimits(tmp_path).paused("processing", URL)
    assert read_json(path)["status"] == "retryable"
    assert all(row["status"] != "review" for row in report["sources"])
    paused = RetryLimits(tmp_path).paused_sources()
    assert paused[0]["url"] == URL and "review" not in paused[0]


@pytest.mark.parametrize("category", ["evidence_expired", "derived_is_offer_extracted: regenerate plan"])
def test_gate_evidence_problems_are_recaptured_not_reviewed(tmp_path, monkeypatch, category):
    path = event(tmp_path)
    monkeypatch.setattr(runner, "prepare_event", lambda *a: {"status": "ready", "operations": [], "review": []})
    monkeypatch.setattr(runner, "render_pending", lambda *a: {"status": "review", "category": category})
    report = runner.process_events(tmp_path, SNAPSHOT)
    saved = read_json(path)
    assert saved["status"] == "retryable" and saved["retry_reason"] == "fresh_scrape_required"
    assert report["sources"][0]["status"] == "retryable"


def test_not_found_page_without_a_live_promotion_is_a_no_op_and_several_are_all_retired():
    graph = {"promotions": [], "offers": [], "items": []}
    assert not_found_plan({"business_id": 1, "url": URL}, graph, {})["operations"] == []
    graph = {"promotions": [{"promotion_id": 3, "is_active": True}, {"promotion_id": 9, "is_active": True}],
             "offers": [{"id": 4, "promotion_id": 9, "is_active": True}], "items": []}
    operations = not_found_plan({"business_id": 1, "url": URL}, graph, {})["operations"]
    assert {(op["table"], op["id"]) for op in operations} == {
        ("clinic_promotions", 3), ("clinic_promotions", 9), ("promo_offer_master", 4)}


def test_http_404_with_a_rendered_screenshot_confirms_removal(tmp_path):
    shot = tmp_path / "screenshot.png"
    shot.write_bytes(b"png")
    browser = {"http_status": 404, "scroll_complete": True, "screenshot_path": str(shot), "text": "Oops! Nothing here."}
    assert confirmed_not_found(browser)
    assert not confirmed_not_found({**browser, "http_status": 200})


def test_redirect_to_the_business_own_website_is_followed_and_third_party_is_reviewed(tmp_path, monkeypatch):
    snapshot = {**SNAPSHOT, "businesses": [{"business_id": 1, "website": "https://new-clinic.test"}],
                "promotions": [{"promotion_id": 3, "business_id": 1, "source_url": URL, "is_active": True}]}
    path = event(tmp_path)
    monkeypatch.setattr(runner, "render_page", lambda *a, **k: {"accessible": True, "final_url": "https://new-clinic.test/specials"})
    monkeypatch.setattr(runner, "extract_evidence", lambda *a: {})
    monkeypatch.setattr(runner, "build_plan", lambda *a, **k: {"status": "ready", "operations": [], "review": []})
    assert runner.prepare_event(path, snapshot, {}, tmp_path)["status"] == "ready"
    path = event(tmp_path, "2")
    monkeypatch.setattr(runner, "render_page", lambda *a, **k: {"accessible": True, "final_url": "https://booking.test/x"})
    review, = runner.prepare_event(path, snapshot, {}, tmp_path)["review"]
    location = review.pop("location")
    assert location.startswith("scripts/run_monitor_price_sync.py:") and location.endswith(":prepare_event")
    assert review == {"reason": "source_redirect_requires_review", "step": "render",
                      "detail": "source_redirect_requires_review"}
    assert read_json(path)["status"] == "review"


def test_businesses_with_their_own_rows_on_a_shared_page_each_get_a_plan():
    snapshot = {**SNAPSHOT, "businesses": [{"business_id": 1, "website": "a.test"}, {"business_id": 2, "website": "a.test"}],
                "promotions": [{"business_id": 1, "source_url": URL}, {"business_id": 2, "source_url": URL}]}
    assert bind_source(URL, snapshot) == [{"business_id": 1, "url": URL}, {"business_id": 2, "url": URL}]


def test_daily_capture_skips_paused_processing_but_recaptures_paused_scrape(tmp_path):
    from utils.monitor_capture import capture_urls
    scrape_failed = "https://b.test/specials"
    limits = RetryLimits(tmp_path)
    for _ in range(3):
        limits.failed("processing", URL, "unsupported_price_evidence")
        limits.failed("scrape", scrape_failed, "ego_scrape_failed")
    failed_at = datetime.fromisoformat(limits.get("processing", URL)["last_failed_at"])
    config = {"monitors": {"daily": {"targets": [{"urls": [URL, scrape_failed]}]}}}

    def captured(at):
        return capture_urls(tmp_path, config, set(), {}, retry_only=False, capture_all=False, started=at)
    # 处理阶段暂停的来源由小时重试每 24 小时重抓，每日任务不选；抓取阶段暂停的来源每天抓（站点失败按天计数）
    assert captured(failed_at + timedelta(days=1)) == {scrape_failed}
    assert captured(failed_at + timedelta(days=7)) == {scrape_failed}


def rejection_plan(digest, *reasons):
    return {"status": "review", "content_digest": digest, "review": [{"reason": reason, "blocking": False} for reason in reasons]}


def test_same_content_and_same_content_rejection_is_final():
    from utils.monitor_review_policy import rejection_repeated
    cached = rejection_plan("d1", "no_validated_offers", "unsupported_price_evidence")
    plan = rejection_plan("d1", "unsupported_price_evidence", "no_validated_offers")
    assert rejection_repeated(plan, cached)
    assert event_status({**plan, "rejection_repeated": True}) == ("excluded", False)


def test_changed_content_is_not_final():
    from utils.monitor_review_policy import rejection_repeated
    assert not rejection_repeated(rejection_plan("d2", "no_validated_offers"), rejection_plan("d1", "no_validated_offers"))


def test_non_content_reasons_are_not_final():
    from utils.monitor_review_policy import rejection_repeated
    assert not rejection_repeated(rejection_plan("d1", "no_validated_offers", "breakpoint_coverage_incomplete"),
                                  rejection_plan("d1", "no_validated_offers", "breakpoint_coverage_incomplete"))
    assert not rejection_repeated(rejection_plan("d1", "no_validated_offers"),
                                  rejection_plan("d1", "no_validated_offers", "unsupported_price_evidence"))


def test_failure_item_records_step_and_service_without_credentials():
    from utils.monitor_review_policy import failure_item
    request = requests.Request("POST", "https://user:secret@api.test:8443/v1/models/x:generate?key=abc#frag").prepare()
    item = failure_item(requests.ConnectionError("boom", request=request), "extract")
    assert item == {"reason": "ConnectionError", "transient": True, "step": "extract",
                    "service": "https://api.test:8443/v1/models/x:generate", "detail": "boom"}
    try:
        try:
            raise requests.ConnectionError("inner", request=request)
        except requests.ConnectionError as inner:
            raise RuntimeError("outer") from inner
    except RuntimeError as outer:
        assert failure_item(outer)["service"] == "https://api.test:8443/v1/models/x:generate"
    assert failure_item(KeyError("x")) == {"reason": "KeyError", "detail": "'x'"}


@pytest.mark.parametrize("error,reason", [
    (LLMAnswerIncomplete("llm_answer_incomplete: finish_reason=MAX_TOKENS"), "llm_answer_incomplete"),
    (LLMAnswerNotJson("llm_answer_not_json: ''"), "llm_answer_not_json"),
])
def test_bad_model_answer_requires_fresh_evidence_without_dispatch(error, reason):
    item = failure_item(error, "extract")
    assert item["reason"] == reason and item["blocking"] is True
    assert event_status({"status": "review", "review": [item]}) == ("retryable", True)
    assert not unexpected(item)


def open_unreadable(path):
    open(path).close()


def test_failure_item_keeps_os_error_fields_and_location(tmp_path):
    from utils.monitor_review_policy import failure_item
    path = tmp_path / "locked.txt"
    path.write_text("x")
    path.chmod(0)
    with pytest.raises(PermissionError) as raised:
        open_unreadable(path)
    item = failure_item(raised.value)
    assert item["reason"] == "PermissionError"
    assert item["errno"] == errno.EACCES and item["filename"] == str(path)
    line = open_unreadable.__code__.co_firstlineno + 1
    assert item["location"] == f"tests/test_monitor_review_policy.py:{line}:open_unreadable"


def test_failure_item_detail_strips_credentials_and_query():
    from utils.monitor_review_policy import failure_item
    with pytest.raises(RuntimeError) as raised:
        raise RuntimeError("failed: https://user:secret@host.test/path?key=abc with url: /path?key=abc")
    item = failure_item(raised.value)
    assert item["reason"] == "RuntimeError"
    assert item["detail"] == "failed: https://host.test/path with url: /path"
    assert "secret" not in item["detail"] and "key=abc" not in item["detail"]


@pytest.mark.parametrize("error,reason", [
    (WriterError("protected_row_or_cascade"), "protected_row_or_cascade"),
    (WriterError("derived_is_offer_extracted: regenerate plan"), "WriterError"),
    (RuntimeError("rendered_browser_unavailable: render slots busy"), "rendered_browser_unavailable"),
    (RuntimeError("unknown_prefix: render slots busy"), "RuntimeError"),
    (RuntimeError("Gemini HTTP 429: slow down"), "extraction_rate_limited"),
    (RuntimeError("Gemini HTTP 402: prepaid credits exhausted"), "extraction_quota_exhausted"),
])
def test_failure_item_keeps_own_categories(error, reason):
    from utils.monitor_review_policy import failure_item
    assert failure_item(error)["reason"] == reason


def request_without_a_scheme():
    requests.get("not-a-url")


def test_failure_item_location_skips_installed_packages():
    from utils.monitor_review_policy import failure_item
    with pytest.raises(requests.exceptions.MissingSchema) as raised:
        request_without_a_scheme()
    line = request_without_a_scheme.__code__.co_firstlineno + 1
    assert failure_item(raised.value)["location"] == f"tests/test_monitor_review_policy.py:{line}:request_without_a_scheme"
