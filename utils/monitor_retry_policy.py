from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit

from utils.monitor_price_store import read_json
from utils.monitor_price_writer_plan import normalize_source_url
from utils.monitor_upstream_results import model_upstream
from utils.service_endpoints import FIRECRAWL_URL, OCR_URL

WRITE_CONFLICTS = frozenset({"duplicate_operation", "idx_promo_offer_active_fingerprint", "rejected_plan_repeated"})
NO_ATTEMPT = frozenset({"run_budget_exhausted", "retry_upstream_deferred"})
MODEL_FAILURES = frozenset({"extraction_rate_limited", "extraction_quota_exhausted",
                            "extraction_credentials_missing", "extraction_credentials_rejected"})
TRANSPORT_FAILURES = frozenset({"HTTPError", "ConnectionError", "ConnectTimeout", "ReadTimeout", "SSLError",
                                "TimeoutError", "TimeoutExpired"})


def retry_upstream(reason: str | None, service: str | None = None, *, stage: str,
                   step: str | None = None) -> str | None:
    """从已知服务地址或明确的失败类别识别共享上游。"""
    if reason == "rendered_browser_unavailable":
        return "ego-lite"
    if reason not in TRANSPORT_FAILURES | MODEL_FAILURES:
        return None
    if service:
        if upstream := model_upstream(service, step):
            return upstream
        endpoint = urlsplit(service)
        for name, url in (("ocr", OCR_URL), ("firecrawl", FIRECRAWL_URL)):
            if endpoint.netloc == urlsplit(url).netloc:
                return name
    elif stage == "scrape" and reason in {"ConnectionError", "ConnectTimeout", "ReadTimeout", "SSLError"}:
        return "firecrawl"
    return None


def failure_upstream(item: Mapping, *, stage: str) -> str | None:
    reason, service, step = item.get("reason"), item.get("service"), item.get("step")
    status = item.get("http_status")
    if reason == "HTTPError" and status is not None and status < 500:
        return None
    upstream = retry_upstream(reason, service, stage=stage, step=step)
    if upstream is None and not service and reason in MODEL_FAILURES:
        detail = item.get("detail") or ""
        if detail.startswith(("Gemini HTTP 429:", "Gemini HTTP 402:")) and step in {"extract", "text"}:
            return "gemini-text"
    return upstream


def legacy_plan_failures(path: Path, plan: dict) -> list[dict]:
    details = list(plan.get("review", []))
    if plan.get("image_failure"):
        details.append(plan["image_failure"])
    image_reasons = {item.get("reason") for item in details if item.get("step") == "image"}
    if plan.get("image_retry_reason"):
        image_reasons.add(plan["image_retry_reason"])
    if image_reasons and not any(item.get("step") == "image" and item.get("service") for item in details):
        image = read_json(path.with_name("image_failure.json"), {})
        if image.get("step") == "image" and image.get("reason") in image_reasons:
            details.append(image)
    return details


def upstream_retry_at(at: datetime, failures: int) -> datetime:
    return at + timedelta(hours=min(6, 2 ** min(max(0, failures - 1), 3)))


def retry_progress(*, capture_due: Iterable[str], capture_reports: Iterable[dict],
                   processing_due: Iterable[str], processing_results: Iterable[dict]) -> dict[str, dict[str, str]]:
    """分别报告本轮到期的来源是未轮到、已尝试仍失败，还是已取得进展。"""
    scrape = {normalize_source_url(url): "waiting" for url in capture_due}
    processing = {normalize_source_url(url): "waiting" for url in processing_due}
    for report in capture_reports:
        for row in report.get("page_errors", []):
            key = normalize_source_url(row["url"])
            if key in scrape:
                scrape[key] = "failed"
        for url in report.get("successful_urls", []):
            key = normalize_source_url(url)
            if key in scrape:
                scrape[key] = "progressed"
    for row in processing_results:
        key = normalize_source_url(row["url"])
        reasons = {item.get("reason") for item in row.get("review", [])} | {row.get("category")}
        if key in processing and not reasons & NO_ATTEMPT:
            queued_sql = row.get("sql_paths") or row.get("sql_path")
            processing[key] = "failed" if row["status"] == "retryable" and not queued_sql else "progressed"
    return {"scrape": scrape, "processing": processing}


def stalled_retries(previous: Mapping[str, Mapping[str, str]],
                    current: Mapping[str, Mapping[str, str]]) -> dict[str, list[str]]:
    """按阶段返回本轮实际失败且上次尝试也失败的归一化来源。"""
    return {stage: sorted(url for url, status in rows.items()
                          if status == "failed" and previous.get(stage, {}).get(url) == "failed")
            for stage, rows in current.items()}


def retry_attempts(previous: Mapping[str, Mapping[str, str]], current: Mapping[str, Mapping[str, str]], *,
                   configured_urls: Iterable[str]) -> dict[str, dict[str, str]]:
    """保留各来源尚未推进的上次实际尝试。未轮到的来源沿用上次结果。"""
    configured = {normalize_source_url(url) for url in configured_urls}
    attempts = {}
    for stage, rows in current.items():
        tried = dict(previous.get(stage, {}))
        tried.update({url: status for url, status in rows.items() if status != "waiting"})
        attempts[stage] = {url: status for url, status in tried.items() if status == "failed" and url in configured}
    return attempts
