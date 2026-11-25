# 只有证据无法判定的情形进入人工审查：用户手工保护、无法唯一对应的 Source/Offer 身份、跨域跳到第三方网站
# 与用户显式关闭的图片写入。临时故障（含凭据被拒，属基础设施故障）等待重试；其余未确认的情形（页面被拦截或为空、
# 模型输出未通过校验、截图或渲染证据不全）不改动现有记录，重新抓取后再处理。
from __future__ import annotations

import http.client
import ssl

from urllib.parse import urlsplit

import requests
import urllib3

from utils.monitor_price_store import digest

REVIEW = {"protected_row_or_cascade", "ambiguous_offer_match", "ambiguous_item_match", "ambiguous_source_campaign",
          "source_business_ambiguous", "source_redirect_requires_review", "image_writes_disabled"}
EXCLUDED = {"membership_source_requires_review", "source_business_missing"}
TRANSIENT = {"rendered_page_failed", "page_not_accessible", "rendered_page_timeout", "rendered_browser_unavailable",
             "TimeoutExpired", "TimeoutError", "HTTPError", "ConnectionError",
             "extraction_credentials_missing", "extraction_credentials_rejected", "extraction_rate_limited", "extraction_quota_exhausted", "JSONDecodeError",
             "fresh_scrape_required", "image_stage_timeout", "image_tiles_missing", "image_capture_incomplete",
             # 单个事件超过运行上限；本次运行的剩余时间不够处理这个事件
             "event_timeout", "run_budget_exhausted"}
# 本轮没有处理完的事件（剩余时间不够、单项超时、子进程异常退出）：没有新结论，审查记录保持原状
UNPROCESSED = frozenset({"run_budget_exhausted", "event_timeout", "event_process_failed"})
# 写入门禁拦下的证据问题：重新抓取渲染即可
RECAPTURE_GATES = {"evidence_expired", "breakpoint_coverage_incomplete", "legacy_image_evidence_requires_refresh",
                   "human_capture_proof_mismatch", "image_capture_expired_requires_refresh",
                   "variant_capture_proof_mismatch", "image_dual_read_required", "image_capture_proof_mismatch",
                   "image_obscured", "image_parent_facts_missing", "image_coverage_incomplete", "image_region_missing",
                   "image_fact_proof_mismatch",
                   # 旧代码生成、仍写 is_offer_extracted 的计划：重新抓取后由现行代码重新生成
                   "derived_is_offer_extracted: regenerate plan"}
# 判定正确的内容拒绝：同一页面内容上得到同一结果，重试没有意义
CONTENT_REJECTIONS = {"offer_raw_text_not_supported", "invalid_conditions_evidence", "unsupported_price_evidence",
                      "per_unit_price_without_stated_rate", "ambiguous_unit_price_context",
                      "unsupported_scope_or_quantity", "no_validated_offers", "no_supported_promo_fact",
                      "duplicate_offer_service", "unresolved_purchase_composition", "unresolved_purchase_choices",
                      "missing_or_invalid_items", "unresolved_image_or_visibility", "expired_campaign_not_written",
                      "all_offers_failed_purchase_semantics", "unrepresentable_delivered_quantity",
                      # utils/db_write_rules 的结构检查：offer 原文与 item_name 的写法问题
                      "blank_raw_text", "unclosed_parenthesis", "unpaired_strikethrough", "estimated_price",
                      "from_price_not_from_model", "empty", "too_long", "multiline", "price_or_discount_words",
                      "unbalanced_parenthesis", "fragment_start", "trailing_punctuation"}
NETWORK_ERRORS =(requests.RequestException, ssl.SSLError, ConnectionError, TimeoutError,
                  http.client.HTTPException, urllib3.exceptions.HTTPError)


def exception_service(exc: BaseException) -> str | None:
    """沿 exc、__cause__、__context__ 找 requests 异常的请求地址，返回 scheme://host/path（不含凭据与查询）。"""
    seen = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        request = getattr(exc, "request", None) if isinstance(exc, requests.RequestException) else None
        if request is not None and request.url:
            parts = urlsplit(request.url)
            return f"{parts.scheme}://{parts.hostname}{f':{parts.port}' if parts.port else ''}{parts.path}"
        exc = exc.__cause__ or exc.__context__
    return None


def failure_item(exc: Exception, step: str | None = None) -> dict:
    """事件处理异常转为审查项。异常文本可能含带凭据的请求地址：只输出本系统的类别或异常类名，
    另附出错的步骤与服务地址（scheme://host/path，不含凭据、查询与片段）。"""
    category = str(exc) if isinstance(exc, RuntimeError) and str(exc).replace("_", "").isalnum() else type(exc).__name__
    if isinstance(exc, RuntimeError) and (str(exc).startswith("Gemini HTTP 429") or str(exc).startswith("LLM HTTP 429")):
        category = "extraction_rate_limited"
    if isinstance(exc, requests.HTTPError) and exc.response is not None:
        category = {402: "extraction_quota_exhausted", 429: "extraction_rate_limited",
                    401: "extraction_credentials_rejected", 403: "extraction_credentials_rejected"}.get(
                        exc.response.status_code, category)
    service = exception_service(exc)
    return {"reason": category, **({"transient": True} if isinstance(exc, NETWORK_ERRORS) else {}),
            **({"step": step} if step is not None else {}), **({"service": service} if service is not None else {})}


def content_digest(evidence: dict, browser: dict) -> str:
    """页面内容摘要：正文 markdown 与渲染的视觉摘要。"""
    return digest([evidence.get("markdown"), browser.get("visual_digest") or ""])


def rejection_repeated(plan: dict, cached: dict | None) -> bool:
    """同一页面内容上，两份计划的拒绝原因相同且全部属于内容拒绝：重试得到同一结果。"""
    if cached is None or plan.get("status") == "ready" or not plan.get("content_digest"):
        return False
    if plan["content_digest"] != cached.get("content_digest"):
        return False
    reasons = {item.get("reason") for item in plan.get("review", [])}
    cached_reasons = {item.get("reason") for item in cached.get("review", [])}
    return bool(reasons) and reasons == cached_reasons and reasons <= CONTENT_REJECTIONS


def needs_review(item: dict) -> bool:
    return item.get("reason") in REVIEW


def event_status(plan: dict) -> tuple[str, bool]:
    """返回 (事件状态, 是否需要重新抓取)。"""
    if plan["status"] == "ready":
        return "planned", False
    if plan.get("rejection_repeated"):
        return "excluded", False
    items =plan.get("review") or [{}]
    reasons = {item.get("reason") for item in items}
    if any(needs_review(item) for item in items):
        return "review", False
    if reasons & EXCLUDED:
        return "excluded", False
    if all(item.get("reason") in TRANSIENT or item.get("transient") for item in items):
        return "retryable", False
    # 计划内的证据问题带 blocking 标记；其余是代码未预料的异常，交人工
    if all("blocking" in item for item in items):
        return "retryable", True
    return "review", False


def gate_status(category: str) -> tuple[str, bool]:
    """待执行 SQL 渲染被门禁拦下时的事件状态。"""
    return ("retryable", True) if category in RECAPTURE_GATES else ("review", False)
