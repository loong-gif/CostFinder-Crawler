# 监控自动处理的判定规则（纯函数）：失败分类、基础设施故障、站点失败天数、移出与复查、人工审查存档。
# 站点一侧的失败按不同的 UTC 日期计数，满 14 天移出监控，每 30 天复查一次；
# 其余失败是流水线自身的问题，由调度任务重试，从不移出监控。
from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

from utils.firecrawl_client import GONE_STATUSES, fetched_content
from utils.monitor_price_writer_plan import normalize_source_url
from utils.monitor_review_policy import REVIEW, UNPROCESSED
from utils.monitor_upstream_results import model_upstream
from utils.page_title import first_h1, is_generic_title
from utils.promo_paths import normalized_host

SITE_REASONS = frozenset({"source_http_404", "source_http_410", "source_http_503_maintenance"})
# AGENTS.md 规定的三类人工审查：Source/Offer 身份、跨域跳到第三方、人工保护
HUMAN_REVIEW = REVIEW
# 凭据被拒是本系统的问题，无论比例都记为基础设施故障
INFRA_REASONS = frozenset({"extraction_credentials_rejected", "extraction_credentials_missing",
                           "extraction_quota_exhausted"})
SHARED_SERVICE_REASONS = frozenset({"extraction_rate_limited", "HTTPError", "ConnectionError",
                                    "TimeoutError", "ReadTimeout", "ConnectTimeout"})
REMOVAL_DAYS = 14
RECHECK_INTERVAL = timedelta(days=30)


def reason_key(reason: str) -> str:
    return reason.split(":", 1)[0].strip()


def classify(reason: str) -> str:
    return "site" if reason_key(reason) in SITE_REASONS else "pipeline"


def access_challenge(text: str) -> bool:
    # 与浏览器渲染的拦截标记一致，避免把拦截页当成源站错误或恢复。
    return any(marker in text.casefold() for marker in ("access denied", "verify you are human",
               "checking your browser", "just a moment", "captcha", "you have been blocked",
               "attention required", "forbidden"))


def same_origin_document(url: str, source: str | None, final: str | None) -> bool:
    if not source or not final:
        return False
    try:
        return (normalize_source_url(source) == normalize_source_url(url)
                and normalized_host(final) == normalized_host(url)
                and bool(normalize_source_url(final)))
    except ValueError:
        return False


def origin_metadata(url: str, response: dict) -> dict:
    """Firecrawl data.metadata 的文档状态与地址，同时核对请求和最终页面归属。"""
    data = (response.get("data") or {}) if response.get("success") is True else {}
    metadata = data.get("metadata") or {}
    source, final = metadata.get("sourceURL"), metadata.get("url")
    if not same_origin_document(url, source, final):
        return {}
    title = str(metadata.get("title") or "")
    if access_challenge(title + "\n" + str(data.get("markdown") or "")[:1000]):
        return {}
    return {key: metadata[key] for key in ("sourceURL", "url", "statusCode", "autoupdater") if key in metadata}


def origin_reason(url: str, metadata: dict) -> str | None:
    source, final = metadata.get("sourceURL"), metadata.get("url")
    if not same_origin_document(url, source, final):
        return None
    status = metadata.get("statusCode")
    if status in GONE_STATUSES:
        return f"source_http_{status}"
    if status == 503 and metadata.get("autoupdater") == "maintenance":
        return "source_http_503_maintenance"
    return None


def attempt_origin_metadata(url: str, attempt: dict) -> dict:
    raw = attempt.get("raw_response") or {}
    fast = raw.get("fast_mode")
    if fast is not None:
        if fast.get("http_status") != 200:
            return {}
        raw = fast.get("body") or {}
    return origin_metadata(url, raw)


def site_failure_reason(row: dict) -> str | None:
    """支持抓取错误及处理结果；只读取经过来源归属核对的文档状态证据。"""
    url = row["url"]
    if reason := origin_reason(url, row.get("origin_http") or {}):
        return reason
    attempts = row.get("failed_attempts") or []
    if attempts:
        # 只用末次抓取的源站证据，避免末次只有工具错误时沿用前次结论。
        return origin_reason(url, attempt_origin_metadata(url, attempts[-1]))
    return origin_reason(url, attempt_origin_metadata(url, row))


def readable_capture(metadata: dict, data: dict) -> bool:
    status = metadata.get("statusCode")
    raw_metadata = data.get("metadata") or {}
    title = str(raw_metadata.get("title") or "") or first_h1(str(data.get("markdown") or ""))
    return bool(metadata and (isinstance(status, int) and 200 <= status < 300
                              or status is None and raw_metadata.get("engine") == "ego")
                and not is_generic_title(title) and fetched_content(data))


def capture_outcomes(reports: list[dict], captures: dict[str, dict] | None = None) -> dict[str, dict]:
    outcomes = {}
    captures = captures or {}
    for report in reports:
        visibility = {normalize_source_url(row["url"]): row for row in report.get("visibility", [])}
        for url in report.get("successful_urls", []):
            key = normalize_source_url(url)
            response = captures.get(key, {}).get("raw_response") or {}
            evidence = origin_metadata(url, response)
            site = origin_reason(url, evidence)
            rendered = visibility.get(key)
            readable = (readable_capture(evidence, response.get("data") or {}) if rendered is None else
                        bool(evidence and rendered.get("accessible") is True
                             and 200 <= (rendered.get("http_status") or 0) < 300))
            outcomes[key] = {"url": url, "stage": "processing", "reason": site, "site_reason": site,
                             "reachable": site is None and readable,
                             "site_evidence": evidence if site else {}, "items": []}
        for row in report.get("page_errors", []):
            key = normalize_source_url(row["url"])
            site = site_failure_reason(row)
            reason = reason_key(row["error"])
            items = [*row.get("failures", []),
                     *(attempt["failure"] for attempt in row.get("failed_attempts", []) if attempt.get("failure"))]
            outcomes[key] = {"url": row["url"], "stage": "scrape", "reason": site or reason, "site_reason": site,
                             "site_evidence": row.get("origin_http") or {}, "reachable": False,
                             "items": [*items, {"reason": reason}]}
    return outcomes


def processing_reason(row: dict) -> str | None:
    """待重试事件的失败原因，站点一侧的原因优先；其他状态不是失败。"""
    if site := site_failure_reason(row):
        return site
    if row["status"] != "retryable":
        return None
    return next((reason_key(item["reason"]) for item in row.get("review", []) if item.get("reason")),
                row.get("category"))


def run_outcomes(reports: list[dict], sources: list[dict], captures: dict[str, dict] | None = None) -> dict[str, dict]:
    """合并同页证据。处理失败原因和站点是否恢复分别记录。"""
    outcomes = capture_outcomes(reports, captures)
    for row in sources:
        key = normalize_source_url(row["url"])
        outcome = outcomes.setdefault(key, {"url": row["url"], "stage": "unobserved", "reason": None,
                                            "site_reason": None, "reachable": False, "items": []})
        outcome["items"].extend(row.get("review", []))
        if row.get("category"):
            outcome["items"].append({"reason": row["category"]})
        if outcome["stage"] == "scrape":
            continue
        site = site_failure_reason(row)
        if site:
            outcome.update(stage="processing", site_reason=site, site_evidence=row.get("origin_http") or {},
                           reachable=False)
        elif row.get("rendered_accessible") is True:
            outcome.update(reason=None, site_reason=None, site_evidence={}, reachable=True, rendered_accessible=True)
        elif not outcome.get("rendered_accessible") and (row["status"] == "retryable" or any(
                item.get("reason") == "source_redirect_requires_review" for item in row.get("review", []))):
            outcome["reachable"] = False
        outcome["reason"] = outcome["site_reason"] or processing_reason(row) or outcome["reason"]
    return outcomes


def infra_faults(outcomes: dict[str, dict], health: list[dict]) -> list[dict]:
    """通用异常同名无法证明来自同一服务。"""
    explicit = defaultdict(set)
    shared = defaultdict(set)
    for key, outcome in outcomes.items():
        host = normalized_host(outcome["url"])
        for item in outcome["items"]:
            reason = reason_key(item.get("reason") or "")
            service = urlsplit(item.get("service") or "").hostname
            if reason in INFRA_REASONS:
                explicit[reason].add(key)
            if reason in SHARED_SERVICE_REASONS and service and normalized_host(service) != host:
                shared[reason, service, model_upstream(item["service"], item.get("step")) or service].add(key)
    faults = list(health)
    faults.extend({"reason": reason, "count": len(keys), "total": len(outcomes)}
                  for reason, keys in sorted(explicit.items()))
    faults.extend({"reason": reason, "service_host": service, "upstream": upstream,
                   "count": len(keys), "total": len(outcomes)}
                  for (reason, service, upstream), keys in sorted(shared.items())
                  if len({normalized_host(outcomes[key]["url"]) for key in keys}) >= 2)
    return faults


def action(at: datetime, outcome: dict, act: str, classification: str, evidence: dict) -> dict:
    return {"time": at.isoformat(), "url": outcome["url"], "stage": outcome["stage"], "reason": outcome["reason"],
            "classification": classification, "action": act, "evidence": evidence}


def site_state(outcome: dict, faults: list[dict]) -> tuple[bool, bool]:
    """返回 (计入站点失败, 已确认恢复)。两项均为 False 表示无结论。"""
    if outcome["site_reason"]:
        service = (outcome.get("site_evidence") or {}).get("service", "firecrawl")
        services = {"egress-proxy", service}
        return not any(fault.get("service") in services for fault in faults), False
    return False, outcome["reachable"]


def recheck(removals: dict, key: str, outcome: dict, *, site: bool, reachable: bool, at: datetime) -> list[dict]:
    removed = removals[key]
    if reachable:
        del removals[key]
        return [action(at, outcome, "restored", "site", {"removed_at": removed["removed_at"]})]
    if site and at >= datetime.fromisoformat(removed["next_recheck_at"]):
        removed["next_recheck_at"] = (at + RECHECK_INTERVAL).isoformat()
        return [action(at, outcome, "recheck_failed", "site",
                       {"next_recheck_at": removed["next_recheck_at"], **outcome.get("site_evidence", {})})]
    return []


def count_site_failure(tracking: dict, removals: dict, key: str, outcome: dict, at: datetime) -> list[dict]:
    entry = tracking.setdefault(key, {"url": outcome["url"], "dates": []})
    entry["dates"] = sorted({*entry["dates"], at.date().isoformat()})
    entry["reason"] = outcome["reason"]
    if len(entry["dates"]) < REMOVAL_DAYS:
        return []
    del tracking[key]
    removals[key] = {"url": outcome["url"], "reason": outcome["reason"], "removed_at": at.isoformat(),
                     "next_recheck_at": (at + RECHECK_INTERVAL).isoformat()}
    return [action(at, outcome, "removed", "site", {"dates": entry["dates"], **outcome.get("site_evidence", {})})]


def advance_sources(tracking: dict, removals: dict, outcomes: dict[str, dict], faults: list[dict],
                    at: datetime) -> list[dict]:
    """就地更新站点失败天数（tracking）与移出名单（removals，键为规范化地址），返回本轮动作。"""
    actions = []
    at = at.astimezone(timezone.utc)
    for key, outcome in sorted(outcomes.items()):
        site, reachable = site_state(outcome, faults)
        if key in removals:
            actions += recheck(removals, key, outcome, site=site, reachable=reachable, at=at)
        elif reachable:
            tracking.pop(key, None)
        elif site:
            actions += count_site_failure(tracking, removals, key, outcome, at)
    return actions


def last_human_outcomes(log_rows: list[dict]) -> dict[str, tuple[str, ...]]:
    """存档里每个来源最后一次的人工审查结论；空元组表示已解决。"""
    last = {}
    for row in log_rows:
        if row["action"] == "awaiting_human":
            last[normalize_source_url(row["url"])] = tuple(row["reason"].split(","))
        elif row["action"] == "resolved":
            last[normalize_source_url(row["url"])] = ()
    return last


def review_actions(sources: list[dict], outcomes: dict[str, dict], last: dict[str, tuple[str, ...]],
                   at: datetime) -> list[dict]:
    """本轮重新抓取并处理过的来源：仍属三类人工审查的存档为等待人工决定（结论变化时再存档），不再需要的记为已解决。"""
    actions = []
    for row in sources:
        key = normalize_source_url(row["url"])
        outcome = outcomes.get(key)
        if outcome is None or outcome["stage"] != "processing":
            continue
        if {item.get("reason") for item in row.get("review", [])} & UNPROCESSED:
            continue
        reasons = {item.get("reason") for item in row.get("review", [])} if row["status"] == "review" else set()
        human = tuple(sorted(reasons & HUMAN_REVIEW))
        previous = last.get(key, ())
        if human and human != previous:
            actions.append({**action(at, {**outcome, "reason": ",".join(human)}, "awaiting_human", "human_review",
                                     {"plan": row.get("plan_path")}), "stage": "review"})
        elif not human and previous:
            actions.append({**action(at, {**outcome, "reason": ",".join(previous)}, "resolved", "human_review",
                                     {"status": row["status"]}), "stage": "review"})
        last[key] = human
    return actions
