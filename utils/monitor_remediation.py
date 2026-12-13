# 监控自动处理的状态：移出监控名单、站点失败天数（状态文件）与只追加的处理存档（costfinder.db 的 remediation 记录）。
# 监控运行是唯一的写入方。
from __future__ import annotations

from datetime import datetime
from pathlib import Path

from utils.monitor_price_store import atomic_json, read_json
from utils.state_db import add_records, all_records
from utils.monitor_price_writer_plan import normalize_source_url
from utils.monitor_remediation_policy import (
    advance_sources, infra_faults, last_human_outcomes, review_actions, run_outcomes,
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


def remediate(root: Path, *, reports: list[dict], sources: list[dict], health: list[dict], at: datetime,
              configured: set[str] | None = None) -> dict:
    """按本轮抓取与处理结果更新站点失败天数、移出名单和人工审查存档。"""
    outcomes = run_outcomes(reports, sources)
    tracking = read_json(root / SITE_FAILURES, {"sources": {}})["sources"]
    removals = load_removals(root)
    if configured is not None:
        active = {normalize_source_url(url) for url in configured}
        tracking = {key: entry for key, entry in tracking.items() if key in active}
    for row in sources:
        key = normalize_source_url(row["url"])
        if key not in outcomes and (row.get("sql_paths") or row["status"] == "completed"):
            tracking.pop(key, None)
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
