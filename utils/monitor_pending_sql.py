from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

from utils.deployed_version import deployed_at
from utils.monitor_image_gate import image_write_block
from utils.monitor_price_writer import plan_summary, render_with_digest
from utils.monitor_price_writer_plan import WriterError, normalize_source_url
from utils.monitor_review_policy import failure_item
from utils.pending_sql import APPLIED_DIR_NAME, pending_dir, write_pending
from utils.pipeline_db import EVIDENCE_MAX_AGE, plan_digest
from utils.state_db import latest_record

# 数据库按内容拒绝过的监控写入（utils/monitor_sql_rejections.py 写入），subject 为归一化来源 URL，正文为累积条目
REJECTION_KIND = "pending_sql_rejection"


def branch_plans(plan) -> list:
    """连锁分店共用来源页面时计划按分店拆成 branches，每家一份；单家商家的计划本身就是唯一一份。"""
    return plan.get("branches") or [plan]


def plan_write_block(plan, journal_dir):
    """任一分店的计划被写入策略拦下时，整个来源页面都不写入。"""
    return next((block for block in (image_write_block(branch, journal_dir) for branch in branch_plans(plan)) if block),
                None)


def recorded_rejections(state_dir: Path, url: str) -> list[dict]:
    """来源页面在当前部署版本下被数据库拒绝过的条目；部署新版本后旧条目失效。"""
    entries = latest_record(state_dir, REJECTION_KIND, normalize_source_url(url))
    if entries is None:
        return []
    version = deployed_at()
    return [entry for entry in entries if entry["deployed_at"] == version]


def render_pending(plan, protections, state_dir: Path) -> dict:
    """返回 {status: pending_sql, sql_paths, ...}、{status: review, category} 或
    {status: retryable, category: rejected_plan_repeated}；不连库。

    连锁分店的计划每家渲染一个 DO 块、写成一个文件，各自在一个事务里提交：几十家分店写进同一个文件时，
    文件超过 Supabase MCP 的请求大小上限，执行任务在这个文件处停止，后面的文件都无法执行。
    正文与数据库拒绝过的文件相同的分店不写文件，回执的 blocked_branches 记下这些分店的 business_id。
    """
    block = plan_write_block(plan, pending_dir(state_dir))
    if block:
        return {"status": "review", "category": block}
    if plan.get("prepared_at"):
        prepared = datetime.fromisoformat(plan["prepared_at"].replace("Z", "+00:00"))
        if datetime.now(timezone.utc) - prepared > EVIDENCE_MAX_AGE:
            return {"status": "review", "category": "evidence_expired"}
    branches = branch_plans(plan)
    try:
        rendered = [render_with_digest(branch, protections) for branch in branches]
    except WriterError as exc:
        return {"status": "review", "category": str(exc), "location": failure_item(exc)["location"],
                **({"blocked_version": deployed_at()} if str(exc) == "duplicate_operation" else {})}
    # GATE-REASON: 数据库拒绝过的事件在页面与现有行都没变时重新规划出相同的 SQL 正文并每小时重交（同一事件相同正文
    # 提交过 20 次）；覆盖整个计划的 plan sha256 含 prepared_at，每次都不同，认不出重复。
    refused = {entry["sql_sha256"] for entry in recorded_rejections(state_dir, plan["source"]["url"])}
    plan_id = str(plan.get("event_id") or plan_digest(plan)[:16])
    paths, blocked = [], []
    for index, (branch, (sql_text, digest)) in enumerate(zip(branches, rendered), start=1):
        if digest in refused:
            blocked.append(branch["source"]["business_id"])
            continue
        summary = {**plan_summary(branch), "business_ids": [branch["source"]["business_id"]]}
        branch_id = plan_id if len(branches) == 1 else f"{plan_id}-b{index}"
        paths.append(str(write_pending(state_dir, branch_id, digest, summary, sql_text)))
    if not paths:
        return {"status": "retryable", "category": "rejected_plan_repeated"}
    return {"status": "pending_sql", "plan_id": plan_id, "sql_paths": paths,
            **({"blocked_branches": blocked} if blocked else {})}


def settle(receipt: dict, state_dir: Path) -> str:
    """回执里 SQL 文件的当前状态：全部移入 applied/ 且没有被阻止的分店为 completed；仍有文件在 pending_sql/ 队列里为
    pending_sql；其余（被拒绝、丢失或有分店被阻止）为 retryable。按分店拆文件之前的回执只有 sql_path 一个文件。"""
    paths = [Path(path) for path in receipt.get("sql_paths") or [receipt["sql_path"]]]
    applied = [(pending_dir(state_dir) / APPLIED_DIR_NAME / path.name).is_file() for path in paths]
    if all(applied) and not receipt.get("blocked_branches"):
        return "completed"
    queued = any(not done and path.is_file() for done, path in zip(applied, paths))
    return "pending_sql" if queued else "retryable"
