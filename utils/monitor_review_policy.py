# 只有三类情形进入人工审查：无法唯一对应的 Source/Offer 身份、跨域跳到第三方网站、人工保护（用户手工保护与显式关闭的
# 图片写入）。临时故障（含凭据被拒，属基础设施故障）等待重试；未确认的情形（页面被拦截或为空、模型输出未通过校验、
# 截图或渲染证据不全）不改动现有记录，重新抓取后再处理；代码未预料的异常原样重试，并分派一次失败处理。
from __future__ import annotations

import http.client
import os
import re
import ssl
import traceback
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

import requests
import urllib3

from utils.llm_http_clients import LLMAnswerIncomplete, LLMAnswerNotJson
from utils.monitor_price_store import digest
from utils.monitor_price_writer_plan import WriterError
from utils.monitor_upstream_results import UpstreamDeferred

REVIEW = {"protected_row_or_cascade", "ambiguous_offer_match", "ambiguous_item_match", "ambiguous_source_campaign",
          "source_business_ambiguous", "source_redirect_requires_review", "image_writes_disabled"}
EXCLUDED = {"membership_source_requires_review", "source_business_missing"}
TRANSIENT = {"rendered_page_failed", "page_not_accessible", "rendered_page_timeout", "rendered_browser_unavailable",
             "TimeoutExpired", "TimeoutError", "HTTPError", "ConnectionError",
             "extraction_credentials_missing", "extraction_credentials_rejected", "extraction_rate_limited", "extraction_quota_exhausted", "JSONDecodeError",
             "fresh_scrape_required", "image_stage_timeout", "image_tiles_missing", "image_capture_incomplete",
             # 单个事件超过运行上限；本次运行的剩余时间不够处理这个事件
             "event_timeout", "run_budget_exhausted", "retry_upstream_deferred",
             # 搜索后端连金丝雀查询也没有结果（utils/topic_search.py）：服务故障，恢复后重试即可
             "SearchUnavailable"}
# 本轮没有处理完的事件（剩余时间不够、单项超时、子进程异常退出）：没有新结论，审查记录保持原状
UNPROCESSED = frozenset({"run_budget_exhausted", "event_timeout", "event_process_failed", "retry_upstream_deferred", "fresh_scrape_required"})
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
                      "unbalanced_parenthesis", "fragment_start", "trailing_punctuation",
                      # 监控写前检查与数据库拒绝过的条目
                      "database_rejected", "hub_child_url", "price_page_without_discount", "empty_promotion_content",
                      "units_in_text_not_delivered"}
NETWORK_ERRORS =(requests.RequestException, ssl.SSLError, ConnectionError, TimeoutError,
                  http.client.HTTPException, urllib3.exceptions.HTTPError)
ROOT = Path(__file__).resolve().parents[1]
# 异常消息里的地址：完整 URL，或以 / 开头的相对地址（urllib3 的 "with url: /path?key=..."）
URL_IN_TEXT = re.compile(r"""(?:[A-Za-z][A-Za-z0-9+.\-]*://|/)[^\s"<>]*""")
DETAIL_LIMIT = 500
# ego-lite 在 CDP 命令内部超时时返回的错误（utils/monitor_rendered_cdp.py 的 _send），任何命令都是页面超时
CDP_COMMAND_TIMEOUT = re.compile(r"rendered_browser_command_failed: [\w.]+: CDP request timed out")


def clean_url(url: str) -> str:
    """地址去掉 userinfo、查询与片段。只按字符串处理，格式错误的地址也不抛出异常。"""
    base = re.split(r"[?#]", url, maxsplit=1)[0]
    return re.sub(r"^([^/]*//)[^/]*@", r"\1", base)


def exception_service(exc: BaseException) -> str | None:
    """沿 exc、__cause__、__context__ 找 requests 异常的请求地址，返回 scheme://host/path（不含凭据与查询）。"""
    seen = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        request = getattr(exc, "request", None) if isinstance(exc, requests.RequestException) else None
        if request is not None and request.url:
            return clean_url(request.url)
        exc = exc.__cause__ or exc.__context__
    return None


def exception_location(exc: BaseException) -> str | None:
    """出错位置 "相对路径:行号:函数名"：.venv 之外的帧里取 utils/、scripts/ 中最深的帧，没有时取最后一帧；
    未抛出过的异常没有位置。"""
    frames = [frame for frame in traceback.extract_tb(exc.__traceback__) if ".venv" not in Path(frame.filename).parts]
    if not frames:
        return None
    own = [frame for frame in frames
           if any(Path(frame.filename).resolve().is_relative_to(ROOT / name) for name in ("utils", "scripts"))]
    frame = (own or frames)[-1]
    return f"{os.path.relpath(Path(frame.filename).resolve(), ROOT)}:{frame.lineno}:{frame.name}"


def failure_item(exc: Exception, step: str | None = None) -> dict:
    """事件处理异常转为审查项。reason 是本系统的类别或异常类名；detail 是异常消息（最多 500 字符），
    其中的地址已清理。异常文本可能含带凭据的请求地址，所以地址只保留 scheme://host/path（不含凭据、查询与片段）。
    另附出错的步骤、服务地址、代码位置，以及 OSError 的 errno 与 filename。"""
    category = "retry_upstream_deferred" if isinstance(exc, UpstreamDeferred) else type(exc).__name__
    if isinstance(exc, (RuntimeError, WriterError)):
        # 本系统自己抛出的类别名；"类别: 说明" 里的类别属于临时故障时取类别
        prefix = str(exc).split(":", 1)[0]
        if str(exc).replace("_", "").isalnum():
            category = str(exc)
        elif prefix in TRANSIENT:
            category = prefix
    if isinstance(exc, RuntimeError) and CDP_COMMAND_TIMEOUT.match(str(exc)):
        category = "rendered_page_timeout"
    http_status = None
    if isinstance(exc, RuntimeError):
        if str(exc).startswith(("Gemini HTTP 429", "LLM HTTP 429")):
            http_status = 429
            category = "extraction_rate_limited"
        elif str(exc).startswith("Gemini HTTP 402"):
            http_status = 402
            category = "extraction_quota_exhausted"
    if isinstance(exc, requests.HTTPError) and exc.response is not None:
        http_status = exc.response.status_code
        category = {402: "extraction_quota_exhausted", 429: "extraction_rate_limited",
                    401: "extraction_credentials_rejected", 403: "extraction_credentials_rejected"}.get(http_status, category)
    unfinished = isinstance(exc, LLMAnswerIncomplete)
    if unfinished:
        category = "llm_answer_not_json" if isinstance(exc, LLMAnswerNotJson) else "llm_answer_incomplete"
    service = exception_service(exc)
    # 先清理地址再截断：截断后的地址可能认不出 userinfo
    detail = URL_IN_TEXT.sub(lambda match: clean_url(match.group()), str(exc))[:DETAIL_LIMIT]
    os_fields = {}
    if isinstance(exc, OSError):
        if exc.errno is not None:
            os_fields["errno"] = exc.errno
        if exc.filename is not None:
            # urllib 的 HTTPError 也是 OSError，它的 filename 是请求地址
            filename = str(exc.filename)
            os_fields["filename"] = clean_url(filename) if "://" in filename else filename
    location = exception_location(exc)
    return {"reason": category, **({"blocking": True} if unfinished else {}),
            **({"transient": True} if isinstance(exc, NETWORK_ERRORS) else {}),
            **({"step": step} if step is not None else {}), **({"service": service} if service is not None else {}),
            **({"http_status": http_status} if http_status is not None else {}),
            "detail": detail, **os_fields, **({"location": location} if location is not None else {})}


@contextmanager
def preserve_image_failure(image_failure: dict | None) -> Iterator[None]:
    """把本次已脱敏的图片诊断附到文本阶段抛出的原始异常。"""
    try:
        yield
    except Exception as exc:
        exc._monitor_image_failure = image_failure
        raise


def failure_items(exc: Exception, step: str | None = None) -> list[dict]:
    """先返回本次其他阶段的诊断，末项始终是决定事件状态的 failure_item(exc, step)。"""
    primary = failure_item(exc, step)
    image_failure = getattr(exc, "_monitor_image_failure", None)
    if image_failure is not None and image_failure["step"] != step:
        return [{**image_failure, "diagnostic_only": True}, primary]
    return [primary]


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
    return not item.get("diagnostic_only") and item.get("reason") in REVIEW


def unexpected(item: dict) -> bool:
    """代码未预料的异常：不是计划内的证据问题（带 blocking 标记），也不是临时故障或已知的审查、排除类别。"""
    return (not item.get("diagnostic_only") and "blocking" not in item and not item.get("transient")
            and item.get("reason") not in REVIEW | EXCLUDED | TRANSIENT)


def awaits_human(event: dict, plan: dict) -> bool:
    """审查事件是否仍属人工审查：计划里有人工审查项，或写入被人工审查类别拦下。"""
    return (any(needs_review(item) for item in plan.get("review", []))
            or event.get("receipt", {}).get("category") in REVIEW)


def event_status(plan: dict) -> tuple[str, bool]:
    """返回 (事件状态, 是否需要重新抓取)。"""
    if plan["status"] == "ready":
        return "planned", False
    if plan.get("rejection_repeated"):
        return "excluded", False
    items = [item for item in (plan.get("review") or []) if not item.get("diagnostic_only")] or [{}]
    reasons = {item.get("reason") for item in items}
    if any(needs_review(item) for item in items):
        return "review", False
    if reasons & EXCLUDED:
        return "excluded", False
    if all(item.get("reason") in TRANSIENT or item.get("transient") for item in items):
        return "retryable", False
    # 计划内的证据问题带 blocking 标记，重新抓取后处理；代码未预料的异常原样重试
    return "retryable", all("blocking" in item for item in items)


def gate_status(category: str) -> tuple[str, bool]:
    """待执行 SQL 渲染被门禁拦下时的 (事件状态, 是否需要重新抓取)。"""
    if category in REVIEW:
        return "review", False
    return "retryable", category in RECAPTURE_GATES
