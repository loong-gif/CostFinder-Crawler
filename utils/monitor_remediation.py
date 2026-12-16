# 监控自动处理的状态：移出监控名单、站点失败天数（状态文件）与只追加的处理存档（costfinder.db 的 remediation 记录）。
# 监控运行是唯一的写入方。
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

from utils.monitor_price_store import atomic_json, read_json
from utils.monitor_rendered_checks import confirmed_not_found
from utils.state_db import add_records, all_records, transaction
from utils.monitor_price_writer_plan import normalize_source_url
from utils.monitor_remediation_policy import (
    access_challenge, advance_sources, attempt_origin_metadata, infra_faults, last_human_outcomes,
    review_actions, run_outcomes, same_origin_document,
)

REMOVALS = "monitor_removals.json"
SITE_FAILURES = "site_failure_days.json"
LOG_KIND = "remediation"


def load_removals(root: Path) -> dict[str, dict]:
    entries = read_json(root / REMOVALS, {"entries": []})["entries"]
    return {normalize_source_url(entry["url"]): entry for entry in entries}


def removed_until_recheck(root: Path, at: datetime) -> set[str]:
    """移出监控且未到复查时间的来源（规范化地址）。"""
    return {key for key, entry in load_removals(root).items() if datetime.fromisoformat(entry["next_recheck_at"]) > at}


def rechecks_due(root: Path, at: datetime) -> set[str]:
    """移出监控且已到复查时间的来源（规范化地址）。"""
    return set(load_removals(root)) - removed_until_recheck(root, at)


def read_log(root: Path) -> list[dict]:
    return all_records(root, LOG_KIND)


def append_log(root: Path, rows: list[dict]) -> None:
    if rows:
        add_records(root, LOG_KIND, rows)


def capture_evidence(root: Path, reports: list[dict], at: datetime) -> dict[str, dict]:
    """读取本轮报告对应的抓取证据，为错误行附上源站状态与实际失败服务。"""
    successful = {normalize_source_url(url) for report in reports for url in report.get("successful_urls", [])}
    errors = [row for report in reports for row in report.get("page_errors", [])]
    wanted = successful | {normalize_source_url(row["url"]) for row in errors}
    if not wanted:
        return {}
    captures, failures = {}, {}
    since = at.astimezone(timezone.utc).isoformat()
    with transaction(root) as db:
        for directory, records in (("evidence", captures), ("failed_evidence", failures)):
            prefix = directory + "/"
            rows = db.execute("select body from documents where path > ? and path < ? and updated_at >= ? "
                              "order by updated_at, path", (prefix, prefix + "\uffff", since)).fetchall()
            for record in rows:
                body = json.loads(record["body"])
                key = normalize_source_url(body["url"])
                if key in wanted and datetime.fromisoformat(body["captured_at"]) >= at:
                    records[key] = body
    for row in errors:
        archived = failures.get(normalize_source_url(row["url"]))
        if not archived or archived["error"] != row["error"]:
            continue
        attempts = archived["failed_attempts"]
        if attempts:
            if evidence := attempt_origin_metadata(row["url"], attempts[-1]):
                row["origin_http"] = evidence
            row["failures"] = [{key: item[key] for key in ("reason", "service", "step") if key in item}
                               for attempt in attempts if (item := attempt.get("failure"))]
    return captures


def attach_rendered_evidence(root: Path, sources: list[dict], at: datetime) -> None:
    """本轮浏览器证据可以确认同源页面恢复，或以完整截图确认 404。"""
    for row in sources:
        plan_path, plan_id = row.get("plan_path"), row.get("plan_id")
        if plan_path:
            directory = Path(plan_path).parent
        elif plan_id and Path(plan_id).name == plan_id:
            directory = root / "sync" / plan_id
        else:
            continue
        browser = read_json(directory / "browser.json", {})
        captured = browser.get("captured_at")
        if not captured or datetime.fromisoformat(captured) < at:
            continue
        url, final = row["url"], browser.get("final_url")
        if (not same_origin_document(url, browser.get("url"), final)
                or access_challenge(f"{browser.get('title') or ''}\n{(browser.get('text') or '')[:1000]}")):
            continue
        status = browser.get("http_status") or 0
        if browser.get("screenshot_path") and confirmed_not_found(browser):
            row["origin_http"] = {"sourceURL": url, "url": final, "statusCode": status, "service": "ego-lite"}
        elif 200 <= status < 300 and browser.get("accessible") is True and browser.get("complete") is True:
            row["rendered_accessible"] = True


def remediate(root: Path, *, reports: list[dict], sources: list[dict], health: list[dict], at: datetime,
              configured: set[str] | None = None) -> dict:
    """按本轮抓取与处理结果更新站点失败天数、移出名单和人工审查存档。"""
    captures = capture_evidence(root, reports, at)
    attach_rendered_evidence(root, sources, at)
    outcomes = run_outcomes(reports, sources, captures)
    tracking = read_json(root / SITE_FAILURES, {"sources": {}})["sources"]
    removals = load_removals(root)
    if configured is not None:
        active = {normalize_source_url(url) for url in configured}
        tracking = {key: entry for key, entry in tracking.items() if key in active}
    faults = infra_faults(outcomes, health)
    actions = [{"time": at.isoformat(), "url": None, "stage": "run", "reason": fault.get("reason", fault.get("service")),
                "classification": "infra", "action": "infra_fault", "evidence": fault} for fault in faults]
    actions += advance_sources(tracking, removals, outcomes, faults, at)
    actions += review_actions(sources, outcomes, last_human_outcomes(read_log(root)), at)
    atomic_json(root / SITE_FAILURES, {"schema_version": 1, "sources": tracking})
    atomic_json(root / REMOVALS, {"schema_version": 1, "entries": sorted(removals.values(), key=lambda e: e["url"])})
    append_log(root, actions)

    def urls(name):
        return [row["url"] for row in actions if row["action"] == name]
    return {"removed": urls("removed"), "restored": urls("restored"), "recheck_failed": urls("recheck_failed"),
            "awaiting_human": [{"url": row["url"], "reasons": row["reason"].split(",")}
                               for row in actions if row["action"] == "awaiting_human"],
            "resolved": urls("resolved"), "infra_faults": faults,
            "site_failures": sorted(({"url": entry["url"], "days": len(entry["dates"]), "reason": entry["reason"]}
                                     for entry in tracking.values()), key=lambda row: (-row["days"], row["url"]))}
