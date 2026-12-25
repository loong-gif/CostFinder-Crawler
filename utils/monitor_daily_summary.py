from __future__ import annotations

from collections import Counter, defaultdict
from datetime import datetime
from pathlib import PurePosixPath
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from utils.monitor_price_writer_plan import normalize_source_url
from utils.monitor_remediation_policy import REMOVAL_DAYS, SITE_REASONS, reason_key, site_failure_reason
from utils.monitor_retry_policy import NO_ATTEMPT, retry_upstream
from utils.monitor_review_policy import CONTENT_REJECTIONS, RECAPTURE_GATES, REVIEW
from utils.monitor_upstream_results import GEMINI_DECISION_URL, STARTLUX_URL

BEIJING = ZoneInfo("Asia/Shanghai")
STAGES = {"scrape": "抓取", "processing": "处理"}
RUN_NAMES = {"full_monitor": "每周监控", "failure_retry": "失败重试",
             "event_processing": "事件处理", "data_quality": "数据质量审计", "state_retention": "历史清理"}
PROTECTIONS = RECAPTURE_GATES | REVIEW | CONTENT_REJECTIONS | NO_ATTEMPT | {
    "fresh_scrape_required", "inaccessible_empty_or_unresolved_evidence", "image_candidates_shadow_or_unresolved",
    "image_capture_incomplete", "image_tiles_missing", "rejected_plan_repeated",
}
DEFERRED = NO_ATTEMPT | {"rejected_plan_repeated", "fresh_scrape_required"}
CONFIRMED_DEFECTS = {"duplicate_operation"}
STALLED_REASON = "重抓连续两轮逾期"


def recorded_at(report):
    return datetime.fromisoformat(report["recorded_at"] if "recorded_at" in report else report["generated_at"])


def beijing(at):
    return at.astimezone(BEIJING).strftime("%Y-%m-%d %H:%M:%S")


def source_rows(report):
    for monitor in report.get("monitors", []):
        for row in monitor.get("page_errors", []):
            yield "scrape", row
    for row in report.get("sources", []):
        yield "processing", row


def source_reasons(stage, row):
    if stage == "scrape":
        return {reason_key(row["error"])}
    reasons = {item["reason"] for item in row.get("review", []) if item.get("reason")}
    if row.get("category"):
        reasons.add(row["category"])
    if row.get("blocked_branches"):
        reasons.add("rejected_plan_repeated")
    return reasons


def failure_items(row):
    yield from row.get("review", [])
    yield from row.get("failures", [])
    yield from row.get("historical_failures", [])
    for attempt in row.get("failed_attempts", []):
        if attempt.get("failure"):
            yield attempt["failure"]


def service_name(service):
    return urlsplit(service).hostname or service


def service_host(service):
    if service.startswith("gemini-"):
        return service_name(GEMINI_DECISION_URL)
    return service_name(STARTLUX_URL) if service == "startlux" else service


def service_label(service):
    host = service_host(service)
    return f"{service} ({host})" if host != service else service


def upstream_failures(stage, row, reasons):
    recorded = set()
    source_host = urlsplit(row["url"]).hostname
    reported = {reason_key(reason) for reason in reasons}
    for item in failure_items(row):
        reason = reason_key(item.get("reason") or "")
        if reason:
            reported.add(reason)
        if reason not in DEFERRED and (service := item.get("service") or item.get("filename")):
            host = urlsplit(service).hostname
            shared = retry_upstream(reason, service, stage=stage, step=item.get("step"))
            if shared:
                recorded.add((shared, reason))
            elif host and host != source_host and reason in {
                    "HTTPError", "ConnectionError", "TimeoutError", "ReadTimeout", "ConnectTimeout"}:
                recorded.add((host, reason))
    for reason in reported - {reason for _, reason in recorded}:
        if reason in {"rendered_page_timeout", "rendered_browser_unavailable"}:
            recorded.add(("ego-lite", reason))
        elif reason in {"llm_answer_incomplete", "llm_answer_not_json"}:
            recorded.add(("decision-model", reason))
        elif service := retry_upstream(reason, stage=stage):
            recorded.add((service, reason))
    return recorded


def historical_render_failure(error):
    status, _, service = error.partition(" for url: ")
    if status.startswith("429 Client Error:") and retry_upstream("HTTPError", service, stage="processing"):
        return {"reason": "extraction_rate_limited", "service": service}
    if status.startswith("402 Client Error:") and retry_upstream("HTTPError", service, stage="processing"):
        return {"reason": "extraction_quota_exhausted", "service": service}
    if error == "rendered_page_timeout" or error.startswith(
            "rendered_browser_command_failed: Page.captureScreenshot: CDP request timed out"):
        return {"reason": "rendered_page_timeout", "service": ""}
    return None


def stalled_sources(report):
    stalled = report.get("stalled_retries")
    if not isinstance(stalled, dict):
        return set()
    progress = report.get("retry_progress", {})
    return {url for stage, urls in stalled.items() for url in urls
            if progress.get(stage, {}).get(url) == "failed"}


def sql_subjects(row):
    paths = row.get("sql_paths") or ([row["sql_path"]] if row.get("sql_path") else [])
    return {path.parent.name if path.name == "apply.sql" else path.name
            for path in map(PurePosixPath, paths)}


def report_sql_subjects(reports):
    return {subject for report in reports for row in report.get("sources", []) for subject in sql_subjects(row)}


def sql_counts(reports, receipts):
    subjects = report_sql_subjects(reports)
    counts = Counter(receipts.get(subject, {}).get("status") for subject in subjects)
    return len(subjects), counts["applied"], counts["rejected"], len(subjects) - counts["applied"] - counts["rejected"]


def classifications(stage, row, reasons, receipts):
    site = site_failure_reason(row)
    external = upstream_failures(stage, row, reasons)
    upstream_reasons = {reason for _, reason in external}
    if site:
        yield "site", site
    if (site == "source_http_404" and "breakpoint_coverage_incomplete" in reasons
            and (row.get("origin_http") or {}).get("service") == "ego-lite"):
        yield "defect", "确认源站故障后仍拦截断点覆盖"
    render_misattribution = bool(row.get("historical_failures"))
    if render_misattribution:
        yield "defect", "上游故障误报为页面不可访问"
    for service, reason in sorted(external):
        yield "external", (service, reason)
    for reason in reasons:
        key = reason_key(reason)
        if key in CONFIRMED_DEFECTS:
            yield "defect", reason
        elif reason in PROTECTIONS:
            yield "protection", reason
        elif key not in upstream_reasons and not (render_misattribution and key == "page_not_accessible") and not (
                site and key in SITE_REASONS | {
                "page_not_accessible", "ego_scrape_failed", "firecrawl_empty_markdown"}):
            yield "unknown", reason
    rejected = [receipts[name] for name in sql_subjects(row) if receipts.get(name, {}).get("status") == "rejected"]
    for guard in {receipt.get("guard") for receipt in rejected}:
        yield "protection", f"SQL 文件被拒绝 [{guard}]" if guard else "SQL 文件被拒绝"
    if any(receipt.get("expired_at_generation") for receipt in rejected):
        yield "defect", "写入生成时已过期的活跃促销"


def processing_status(row, reasons, receipts):
    if reasons & DEFERRED:
        return None
    if row.get("blocked_branches") or row.get("status") == "retryable":
        return "failed"
    subjects = sql_subjects(row)
    if subjects:
        states = {receipts.get(name, {}).get("status") for name in subjects}
        if "rejected" in states:
            return "failed"
        return "succeeded" if states == {"applied"} and row.get("status") in {"pending_sql", "completed"} else "waiting"
    return "succeeded" if row.get("status") == "completed" else None


def recoveries(reports, receipts, baseline):
    failures, successes = {}, {}
    for report in ([baseline] if baseline else []) + reports:
        for row in report.get("paused_retries", []):
            key = row["retry_stage"], normalize_source_url(row["url"])
            at = datetime.fromisoformat(row["last_failed_at"])
            failures[key] = max(at, failures.get(key, at))
    for report in reports:
        at = recorded_at(report)
        outcomes = defaultdict(set)
        for monitor in report.get("monitors", []):
            for url in monitor.get("successful_urls", []):
                outcomes["scrape", normalize_source_url(url)].add("succeeded")
        for stage, row in source_rows(report):
            status = ("failed" if stage == "scrape" else
                      processing_status(row, source_reasons(stage, row), receipts))
            if status:
                outcomes[stage, normalize_source_url(row["url"])].add(status)
        for key, states in outcomes.items():
            if "failed" in states:
                failures[key] = max(at, failures.get(key, at))
            elif states == {"succeeded"}:
                successes[key] = at
    return {key for key in failures.keys() & successes.keys() if successes[key] > failures[key]}


def split_counts(entries, deployment):
    sources = {url for _, url in entries if url}
    total = f"{len(entries)} 次、{len(sources)} 个来源"
    if deployment is None:
        return total
    before = [(at, url) for at, url in entries if at < deployment]
    after = [(at, url) for at, url in entries if at >= deployment]
    return (f"{total}（部署前 {len(before)} 次/{len({url for _, url in before if url})} 个来源，"
            f"部署后 {len(after)} 次/{len({url for _, url in after if url})} 个来源）")


def recurrence(rows, deployment):
    if deployment is None:
        return ""
    seen = set()
    repeated = 0
    for at, url in sorted({(at, url) for at, url in rows if url}):
        if at >= deployment and url in seen:
            repeated += 1
        seen.add(url)
    return f"，部署后同来源复发 {repeated} 次" if repeated else ""


def issue_lines(title, groups, deployment, *, external=False):
    if not groups:
        return [f"{title} 无"]
    entries = [entry for rows in groups.values() for entry in rows]
    lines = [f"{title} {split_counts(entries, deployment)}"]
    if external:
        by_service = defaultdict(dict)
        for (service, reason), rows in groups.items():
            by_service[service][reason] = rows
        for service, reasons in sorted(by_service.items()):
            events = {entry for rows in reasons.values() for entry in rows}
            runs = len({at for at, _ in events})
            details = "、".join(f"{reason} {len(rows)}" for reason, rows in sorted(reasons.items()))
            lines.append(f"  · {service_label(service)} 涉及 {runs} 轮，{split_counts(events, deployment)}"
                         f"{recurrence(events, deployment)}，{details}")
    else:
        for reason, rows in sorted(groups.items(), key=lambda item: (-len(item[1]), item[0])):
            lines.append(f"  · {reason} {split_counts(rows, deployment)}{recurrence(rows, deployment)}")
    return lines


def tracked_site_line(latest):
    if latest is None:
        return None
    tracked = {normalize_source_url(row["url"]): row["days"]
               for row in latest["remediation"].get("site_failures", []) if row["reason"] in SITE_REASONS}
    return (f"站点计数清单 {len(tracked)} 个有明确源站状态的来源，最长 {max(tracked.values(), default=0)}/{REMOVAL_DAYS} 天，"
            f"采样 {beijing(recorded_at(latest))}")


def backlog_line(latest, start):
    if latest is None or "paused_retries" not in latest:
        return "历史积压 缺少暂停清单"
    paused = latest["paused_retries"]
    historical = [row for row in paused
                  if start is None or datetime.fromisoformat(
                      row["failed_at"] if row.get("waiting_for_write_fix") else row["first_failed_at"]) < start]
    stages = Counter(row["retry_stage"] for row in historical)
    sources = {normalize_source_url(row["url"]) for row in historical}
    detail = "，".join(f"{name} {stages[stage]}" for stage, name in STAGES.items())
    return (f"历史积压 {len(historical)} 项、{len(sources)} 个来源（{detail}），"
            f"暂停清单共 {len(paused)} 项，采样 {beijing(recorded_at(latest))}")


def retry_line(latest):
    if not latest or "retry_progress" not in latest:
        return None
    progress = Counter(status for stage in latest["retry_progress"].values() for status in stage.values())
    previous_failed = {url for stage in latest.get("retry_attempts", {}).values()
                       for url, status in stage.items() if status == "failed"}
    return (f"最近一轮重试 未轮到 {progress['waiting']} 项，已推进 {progress['progressed']} 项，"
            f"实际失败 {progress['failed']} 项，连续实际失败 {len(stalled_sources(latest))} 个来源，"
            f"上次实际尝试仍失败 {len(previous_failed)} 个来源")


def daily_summary(reports, *, start=None, end=None, deployment=None, receipts=None, sampled_at=None, baseline=None):
    receipts = receipts or {}
    reports = sorted(reports, key=recorded_at)
    latest = reports[-1] if reports else None
    if isinstance(deployment, str):
        deployment = datetime.fromisoformat(deployment)
    tasks = Counter(report.get("task") or report.get("run_type") or "未知任务" for report in reports)
    generated, applied, rejected, waiting = sql_counts(reports, receipts)
    lines = [f"【CostFinder 监控每日摘要】{len(reports)} 轮，生成 SQL {generated} 份",
             f"SQL 执行成功 {applied} 份，拒绝 {rejected} 份，等待回执 {waiting} 份"]
    if start and end:
        lines.append(f"统计范围 {beijing(start)} 至 {beijing(end)} 前（北京时间）")
    if latest:
        lines.append(f"最新报告记录 {beijing(recorded_at(latest))}")
    if sampled_at:
        lines.append(f"SQL 状态采样 {beijing(sampled_at)}")
    lines.append("实际任务 " + ("，".join(f"{RUN_NAMES.get(task, task)} {count} 轮"
                                      for task, count in sorted(tasks.items())) or "无"))
    lines.append(f"部署时间 {beijing(deployment)}" if deployment else "部署时间缺失")
    groups = defaultdict(lambda: defaultdict(list))
    observed = []
    for report in reports:
        at = recorded_at(report)
        represented = Counter()
        for stage, row in source_rows(report):
            url = normalize_source_url(row["url"])
            reasons = source_reasons(stage, row)
            observed.extend((at, url) for _ in reasons)
            for category, detail in classifications(stage, row, reasons, receipts):
                groups[category][detail].append((at, url))
                if category == "external":
                    represented[stage, url if stage == "processing" else None, detail] += 1
        for call in report.get("upstream_failures", []):
            url = normalize_source_url(call["url"]) if call.get("url") else None
            status = call.get("http_status")
            reason = {429: "extraction_rate_limited", 402: "extraction_quota_exhausted",
                      401: "extraction_credentials_rejected", 403: "extraction_credentials_rejected"}.get(
                          status, call["reason"])
            detail = (call["upstream"], reason)
            key = (call["stage"], url, detail)
            if represented[key]:
                represented[key] -= 1
                continue
            groups["external"][call["upstream"], f"HTTP {status}" if status else reason].append((at, url))
        health = {service_name(fault["service"]) for fault in [
            *report.get("health_failures", []), *(report.get("remediation") or {}).get("infra_faults", [])]
                  if fault.get("service")}
        for service in sorted(health):
            groups["external"][service, "健康检查失败"].append((at, None))
    lines.append(f"报告所载原因 {split_counts(observed, deployment)}")
    for category, title in (("defect", "新增程序缺陷"), ("external", "外部服务故障"),
                            ("site", "真实网站故障"), ("protection", "正常保护与延期")):
        lines.extend(issue_lines(title, groups[category], deployment, external=category == "external"))
        if category == "site":
            latest_sites = next((report for report in reversed(reports) if report.get("remediation")), None)
            if tracked := tracked_site_line(latest_sites):
                lines.append(tracked)
    if retry := retry_line(next((report for report in reversed(reports) if "retry_progress" in report), None)):
        lines.append(retry)
    lines.append(backlog_line(next((report for report in reversed(reports) if "paused_retries" in report), None), start))
    recovered = recoveries(reports, receipts, baseline)
    stage_counts = Counter(stage for stage, _ in recovered)
    lines.append(f"已恢复问题 {len({url for _, url in recovered})} 个来源（" +
                 "，".join(f"{name} {stage_counts[stage]}" for stage, name in STAGES.items()) + "）")
    if groups["unknown"]:
        lines.extend(issue_lines("证据不足的原报告原因", groups["unknown"], deployment))
    return "\n".join(lines)
