"""monitor 计划到 pending SQL：写入前的策略门（图片证据、证据时效），通过后渲染 DO 块并写入 pending_sql/。"""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

from utils.monitor_image_gate import image_write_block
from utils.monitor_price_writer import plan_summary, render_apply
from utils.monitor_price_writer_plan import WriterError
from utils.pending_sql import APPLIED_DIR_NAME, pending_dir, write_pending
from utils.pipeline_db import EVIDENCE_MAX_AGE, plan_digest


def branch_plans(plan) -> list:
    """连锁分店共用来源页面时计划按分店拆成 branches，每家一份；单家商家的计划本身就是唯一一份。"""
    return plan.get("branches") or [plan]


def plan_write_block(plan, journal_dir):
    """任一分店的计划被写入策略拦下时，整个来源页面都不写入。"""
    return next((block for block in (image_write_block(branch, journal_dir) for branch in branch_plans(plan)) if block),
                None)


def render_pending(plan, protections, state_dir: Path) -> dict:
    """返回 {status: pending_sql, sql_paths, ...} 或 {status: review, category}；不连库。

    连锁分店的计划每家渲染一个 DO 块、写成一个文件，各自在一个事务里提交：几十家分店写进同一个文件时，
    文件超过 Supabase MCP 的请求大小上限，执行任务在这个文件处停止，后面的文件都无法执行。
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
        rendered = [render_apply(branch, protections) for branch in branches]
    except WriterError as exc:
        return {"status": "review", "category": str(exc)}
    digest = plan_digest(plan)
    plan_id = str(plan.get("event_id") or digest[:16])
    paths = []
    for index, (branch, sql_text) in enumerate(zip(branches, rendered), start=1):
        summary = {**plan_summary(branch), "business_ids": [branch["source"]["business_id"]]}
        branch_id = plan_id if len(branches) == 1 else f"{plan_id}-b{index}"
        paths.append(str(write_pending(state_dir, branch_id, digest, summary, sql_text)))
    return {"status": "pending_sql", "plan_id": plan_id, "plan_sha256": digest, "sql_paths": paths}


def settle(receipt: dict, state_dir: Path) -> str:
    """pending_sql 事件的当前状态：全部文件已移入 applied/ 为 completed；其余文件都还在 pending_sql/ 为 pending_sql；
    有文件被拒绝或丢失为 retryable。按分店拆文件之前的回执只有 sql_path 一个文件。"""
    paths = [Path(path) for path in receipt.get("sql_paths") or [receipt["sql_path"]]]
    applied = [(pending_dir(state_dir) / APPLIED_DIR_NAME / path.name).is_file() for path in paths]
    if all(applied):
        return "completed"
    return "pending_sql" if all(done or path.is_file() for done, path in zip(applied, paths)) else "retryable"
