# 凭据来自环境变量 FEISHU_APP_ID、FEISHU_APP_SECRET，收件人为 FEISHU_NOTIFY_OPEN_ID
from __future__ import annotations

import json
import os
from collections import Counter
from datetime import datetime
from urllib.parse import urlsplit
from typing import Any, Mapping, Sequence
from zoneinfo import ZoneInfo

import requests

from utils.monitor_remediation_policy import INFRA_REASONS, REMOVAL_DAYS, classify, reason_key
from utils.monitor_review_policy import RECAPTURE_GATES, REVIEW

FEISHU_API = "https://open.feishu.cn/open-apis"
RUN_NAMES = {"full_monitor": "每周监控", "failure_retry": "失败重试", "event_processing": "事件处理", "data_quality": "数据质量审计"}
MAX_LISTED = 5
MAX_HUMAN_LISTED = 2
PACIFIC = ZoneInfo("America/Los_Angeles")


def pacific_time(value: str) -> str:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(PACIFIC).strftime("%Y-%m-%d %H:%M PT")


def run_reasons(report):
    if report.get("stalled_retries"):
        yield "重抓连续两轮逾期"
    for monitor in report.get("monitors", []):
        for row in monitor.get("page_errors", []):
            yield reason_key(row["error"])
    for row in report.get("sources", []):
        if row.get("category"):
            yield row["category"]
        for reason in {item.get("reason") for item in row.get("review", [])}:
            if reason and reason != row.get("category"):
                yield reason
        if row.get("blocked_branches"):
            yield "pending_sql_rejected"


def alert_reasons(report):
    reasons = set(run_reasons(report)) & (INFRA_REASONS | {
        "event_process_failed", "pending_sql_rejected", "pending_sql_missing", "duplicate_operation", "重抓连续两轮逾期"})
    for fault in report.get("remediation", {}).get("infra_faults", []):
        reasons.add(fault.get("service") or fault["reason"])
    reasons.update(fault["service"] for fault in report.get("health_failures", []))
    rows = report.get("sources", [])
    common = None
    for row in rows:
        category = row.get("category")
        if category and category not in RECAPTURE_GATES | REVIEW | {"rejected_plan_repeated"}:
            reasons.add(category)
        services = {urlsplit(item["service"]).hostname for item in row.get("review", [])
                    if item.get("service") and (item.get("transient") or item.get("reason") == "extraction_rate_limited")}
        common = services if common is None else common & services
    if len({urlsplit(row["url"]).hostname for row in rows}) > 1 and all(
            row["status"] == "retryable" for row in rows):
        reasons.update(filter(None, common))
    return sorted(reasons)


def daily_summary(reports):
    counts = Counter(reason for report in reports for reason in run_reasons(report))
    files = sum(len(row.get("sql_paths", [])) for report in reports for row in report.get("sources", []))
    lines = [f"【CostFinder 监控每日摘要】{len(reports)} 轮，生成 SQL {files} 份",
             "本日记录的原因及次数 " + ("，".join(f"{key} {n}" for key, n in counts.most_common()) or "无")]
    latest = next((r for r in reversed(reports) if r.get("remediation")), None)
    if latest:
        lines.append("最近一轮有抓取记录的状态")
        lines.extend(remediation_lines(latest))
    return "\n".join(lines)


def report_message(report: Mapping[str, Any], *, started_at: str, exit_code: int) -> str:
    monitors = report.get("monitors", [])
    pages = sum(row.get("total_pages", 0) for row in monitors)
    failed = sum(row.get("error", 0) for row in monitors)
    enqueued = sum(row.get("meaningful_events", 0) for row in monitors)
    minutes = (datetime.fromisoformat(report["generated_at"]) - datetime.fromisoformat(started_at)).total_seconds() / 60
    counts = report.get("source_status_counts", {})
    lines = [f"【CostFinder {RUN_NAMES.get(report.get('run_type'), report.get('run_type'))}】{pacific_time(started_at)}，"
             f"用时 {minutes:.0f} 分钟，退出码 {exit_code}"]
    firecrawl = report.get("firecrawl")
    if firecrawl:
        lines.append(f"Firecrawl 监控：{firecrawl.get('pages', 0)} 页，本轮读取检查 {firecrawl.get('checks', 0)} 次，"
                     f"有变化 {firecrawl.get('changed', 0)}，判定与促销或会员有关 {firecrawl.get('meaningful', 0)}，"
                     f"抓不到 {firecrawl.get('error', 0)}")
    lines.append(f"抓取：{pages} 页，成功 {pages - failed}，失败 {failed}，入队处理 {enqueued}")
    status_text = "，".join(f"{status} {count}" for status, count in sorted(counts.items())) or "无"
    lines.append(f"事件：处理 {report.get('selected_events', 0)} 个（{status_text}）；"
                 f"到期活动核验 {report.get('expiry_checks_enqueued', 0)}，数据质量复查 {report.get('quality_checks_enqueued', 0)}")
    pending = [row for row in report.get("sources", []) if row.get("sql_paths") or row.get("status") == "pending_sql"]
    files = sum(len(row.get("sql_paths") or [row]) for row in pending)
    lines.append(f"本轮生成 SQL {files} 份")
    for row in pending[:MAX_LISTED]:
        lines.append(f"  · {row['url']}")
    lines.extend(remediation_lines(report))
    lines.extend(final_rejection_lines(report))
    errors = [error for row in monitors for error in row.get("page_errors", [])]
    if errors:
        lines.append(f"抓取失败页面（列出 {min(len(errors), MAX_LISTED)}/{len(errors)}）：")
        lines.extend(f"  · {error['url']} — {error['error']}" for error in errors[:MAX_LISTED])
    return "\n".join(lines)


def remediation_lines(report: Mapping[str, Any]) -> list[str]:
    """本轮自动处理：移出、恢复、复查、等待人工决定、基础设施故障、站点失败计数与按原因分组的流水线问题。"""
    remediation = report.get("remediation")
    if remediation is None:
        return []
    awaiting = remediation["awaiting_human"]
    lines = [f"自动处理：移出监控 {len(remediation['removed'])}，恢复监控 {len(remediation['restored'])}，"
             f"复查未恢复 {len(remediation['recheck_failed'])}，等待人工决定 {len(awaiting)}，"
             f"已解决 {len(remediation['resolved'])}"]
    if awaiting:
        lines.append(f"等待人工决定（列出 {min(len(awaiting), MAX_HUMAN_LISTED)}/{len(awaiting)}）：")
        lines.extend(f"  · {row['url']} — {', '.join(row['reasons'])}" for row in awaiting[:MAX_HUMAN_LISTED])
    if remediation["infra_faults"]:
        faults = [f"{fault['service']} 健康检查失败 {fault['error']}" if "service" in fault
                  else f"{fault['reason']} {fault['count']}/{fault['total']} 页" for fault in remediation["infra_faults"]]
        lines.append("基础设施故障（不计入来源天数）：" + "；".join(faults))
    if remediation["site_failures"]:
        lines.append(f"站点无法访问：{len(remediation['site_failures'])} 个来源在计数，"
                     f"最长 {remediation['site_failures'][0]['days']}/{REMOVAL_DAYS} 天")
    groups = {}
    for row in report.get("paused_retries", []):
        if classify(row["last_reason"]) == "pipeline":
            groups.setdefault((row["retry_stage"], row["last_reason"]), []).append(
                datetime.fromisoformat(row["last_failed_at"].replace("Z", "+00:00")))
    if groups:
        ordered = sorted(groups.items(), key=lambda pair: (-len(pair[1]), pair[0]))
        lines.append("历史暂停记录（按阶段统计）：" + "，".join(
            f"{stage} {reason} {len(rows)} 条（最近失败 {max(rows).astimezone(PACIFIC).strftime('%m-%d')}）"
            for (stage, reason), rows in ordered))
    return lines


def final_rejection_lines(report: Mapping[str, Any]) -> list[str]:
    """本轮因同一页面内容上重复的内容拒绝而终结的来源，按原因分组计数。"""
    final = report.get("final_rejections", [])
    if not final:
        return []
    counts = Counter(reason for row in final for reason in row["reasons"])
    return [f"页面信息不足、已终结 {len(final)} 个：" + "，".join(
        f"{reason} {count}" for reason, count in sorted(counts.items(), key=lambda pair: (-pair[1], pair[0])))]


def crash_message(*, run_type: str, started_at: str, exit_code: int, log_tail: Sequence[str]) -> str:
    lines = [f"【CostFinder {RUN_NAMES.get(run_type, run_type)}】{pacific_time(started_at)} 运行异常终止，退出码 {exit_code}，"
             "本轮没有生成运行报告。", "日志末尾："]
    return "\n".join(lines + list(log_tail))


def send_text(text: str) -> str:
    token = requests.post(f"{FEISHU_API}/auth/v3/tenant_access_token/internal", timeout=30,
                          json={"app_id": os.environ["FEISHU_APP_ID"],
                                "app_secret": os.environ["FEISHU_APP_SECRET"]})
    token.raise_for_status()
    body = token.json()
    if body["code"] != 0:
        raise RuntimeError(f"feishu_token_failed: {body['code']} {body.get('msg')}")
    sent = requests.post(f"{FEISHU_API}/im/v1/messages", params={"receive_id_type": "open_id"}, timeout=30,
                         headers={"Authorization": f"Bearer {body['tenant_access_token']}"},
                         json={"receive_id": os.environ["FEISHU_NOTIFY_OPEN_ID"], "msg_type": "text",
                               "content": json.dumps({"text": text}, ensure_ascii=False)})
    sent.raise_for_status()
    result = sent.json()
    if result["code"] != 0:
        raise RuntimeError(f"feishu_send_failed: {result['code']} {result.get('msg')}")
    return result["data"]["message_id"]
