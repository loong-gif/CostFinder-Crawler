# 结算监控事件的待执行 SQL：读取 rejected/ 里文件头的正文哈希与错误原文，内容类拒绝定位到 offer、促销或整个文件，
# 按来源页面累积记录。同一部署版本内，下一次规划单独排除被拒的 offer 或促销，正文相同的文件不再生成
# （utils/monitor_pending_sql.py）。
from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path

from utils import db_rejection
from utils.deployed_version import deployed_at
from utils.monitor_pending_sql import REJECTION_KIND, branch_plans, recorded_rejections, settle
from utils.monitor_price_retry import RetryLimits
from utils.monitor_price_store import atomic_json, read_json
from utils.monitor_price_writer_plan import normalize_source_url
from utils.monitor_retry_policy import WRITE_CONFLICTS
from utils.offer_fingerprint import normalize_offer_raw_text
from utils.pending_sql import REJECTED_DIR_NAME, pending_dir, read_header
from utils.state_db import add_record

DIGEST_PREFIX = "plan sha256 "
# 连锁分店的文件名以 -b<序号> 结尾，序号从 1 起对应 plan["branches"]
BRANCH_SUFFIX = re.compile(r"-b(\d+)$")


def is_write_conflict(parsed: dict) -> bool:
    """数据库已确认的唯一键冲突，抽取结构类冲突仍保留一次重抽。"""
    return parsed["sqlstate"] == "23505" and not db_rejection.is_extraction_rejection(parsed)


def offer_reference(branch: dict, location: dict) -> tuple[str, int | None]:
    """(offer_key, 已有 offer 的 id)。负数是计划内新建 offer 的局部引用，重新规划后不再有效，只按原文识别。"""
    ref = location["offer_id"]
    written = next((op["values"]["offer_raw_text"] for op in branch["operations"]
                    if op["table"] == "promo_offer_master" and op["id"] == ref
                    and "offer_raw_text" in op["values"]), None)
    if written is not None:
        return normalize_offer_raw_text(written), ref if ref > 0 else None
    previous = next(row["offer_raw_text"] for row in branch["before"]["offers"] if row["id"] == ref)
    return normalize_offer_raw_text(previous), ref


def rejection_entry(branch: dict, header: list[str], parsed: dict) -> dict:
    location = db_rejection.localize(parsed, branch)
    offer_key, offer_id = offer_reference(branch, location) if location["scope"] == "offer" else (None, None)
    digest = next(line.removeprefix(DIGEST_PREFIX) for line in header if line.startswith(DIGEST_PREFIX))
    entry = {"deployed_at": deployed_at(), "business_id": branch["source"]["business_id"], "sql_sha256": digest,
             "guard": parsed["guard"], "scope": location["scope"], "offer_key": offer_key, "offer_id": offer_id}
    if db_rejection.is_extraction_rejection(parsed):
        entry["error"] = parsed["message"]
        entry["reextract_attempts"] = 0
    return entry


def rejected_entries(root: Path, event: dict, receipt: dict) -> list[dict]:
    """回执里被数据库按内容拒绝的文件；证据过期、数据已变化等拒绝重新规划即可通过，不记录。"""
    entries = []
    for sent in map(Path, receipt.get("sql_paths") or [receipt["sql_path"]]):
        path = pending_dir(root) / REJECTED_DIR_NAME / sent.name
        if not path.is_file():
            continue
        parsed = db_rejection.parse(path.with_name(path.name + ".error.txt").read_text(encoding="utf-8"))
        if not db_rejection.is_content_rejection(parsed):
            continue
        plan_path = Path(event["plan_path"])
        plan = read_json(plan_path)
        if plan is None:
            if event.get("status") in {"superseded", "excluded"}:
                continue
            raise FileNotFoundError(plan_path)
        header = read_header(path)
        # 旧回执可能指向已替换的计划。SQL 写入时把计划的 prepared_at 记录为 evidence_at。
        if f"evidence_at {plan['prepared_at']}" not in header:
            continue
        branches = branch_plans(plan)
        index = int(BRANCH_SUFFIX.search(path.stem).group(1)) - 1 if len(branches) > 1 else 0
        entry = rejection_entry(branches[index], header, parsed)
        if is_write_conflict(parsed):
            # 写入冲突保留 SQL 正文拦截。部署或证据更新后，可以重新规划原有 offer。
            entry.update(write_conflict=True, scope="file", offer_key=None, offer_id=None)
            if datetime.fromisoformat(entry["deployed_at"]) > datetime.fromisoformat(plan["prepared_at"]):
                # 旧版生成的 SQL 在本轮才结算，不能把旧版正文归到目前的部署。
                entry.update(deployed_at=None, prepared_at=plan["prepared_at"])
        entries.append(entry)
    return entries


def record_rejections(root: Path, url: str, entries: list[dict]) -> None:
    known = recorded_rejections(root, url)
    added = [entry for entry in entries if entry not in known]
    if added:
        add_record(root, REJECTION_KIND, known + added, subject=normalize_source_url(url))


def unsettled(event: dict) -> bool:
    """事件带着尚未结算的 SQL 回执：结算时要读取 plan.json 与回执里的 SQL 文件（保留清理据此保留它们）。"""
    receipt = event.get("receipt", {})
    return event.get("status") != "completed" and bool(receipt.get("sql_paths") or receipt.get("sql_path"))


def settle_event(root: Path, path: Path, event: dict, limits: RetryLimits) -> bool:
    """结算带 SQL 回执的未完成事件，返回回执里是否仍有文件在队列（仍有时不结算）。

    内容类拒绝记录下来，事件回到 retryable、删除回执并计一次失败；全部执行成功的 pending_sql 事件为 completed；
    其余 pending_sql 事件回到 retryable。已被取代的事件只记录拒绝，状态与失败计数不变。
    """
    if not unsettled(event):
        return False
    receipt = event["receipt"]
    state = settle(receipt, root)
    if state == "pending_sql":
        return True
    entries = rejected_entries(root, event, receipt)
    record_rejections(root, event["url"], entries)
    status = event.get("status")
    if entries and status in ("pending_sql", "retryable"):
        event.update(status="retryable", retry_reason="pending_sql_rejected", db_rejected=True)
        event.pop("receipt")
        conflict = next((entry for entry in entries if entry.get("write_conflict")), None)
        reason = (conflict or entries[0])["guard"] or ("rejected_plan_repeated" if conflict else "pending_sql_rejected")
        if conflict or reason in WRITE_CONFLICTS:
            plan = read_json(Path(event["plan_path"]))
            limits.record_write_block(event, reason, failed_at=plan["prepared_at"])
        else:
            limits.failed("processing", event["url"], reason)
    elif state == "completed":
        event.pop("db_rejected", None)
        if status == "pending_sql":
            event["status"] = "completed"
            limits.succeeded("processing", event["url"])
        else:
            event.pop("receipt")
    else:
        if status == "pending_sql" and receipt.get("blocked_branches"):
            event.update(status="retryable", retry_reason="rejected_plan_repeated")
            plan = read_json(Path(event["plan_path"]))
            limits.record_write_block(event, "rejected_plan_repeated", failed_at=plan["prepared_at"])
        elif status == "pending_sql":
            event.update(status="retryable", retry_reason="pending_sql_missing")
        event.pop("receipt")
    atomic_json(path, event)
    return False
