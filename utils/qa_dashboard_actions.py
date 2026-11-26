# offer QA 看板的写操作：看板只有只读数据库令牌，数据库写入生成 pending SQL 文件，由本机 pending-sql --apply
# 经 Supabase MCP 执行；复查请求写入状态目录，由监控任务读取（utils/monitor_event_queue.py）。
from __future__ import annotations

import json
import os
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

from utils import row_corrections
from utils.monitor_event_queue import RECHECK_REQUEST_DIR, manual_recheck_requests
from utils.monitor_price_store import atomic_json, json_default
from utils.monitor_price_writer_plan import normalize_source_url
from utils.monitor_source_binding import is_membership_source
from utils.pending_sql import APPLIED_DIR_NAME, REJECTED_DIR_NAME, pending_dir, read_header, write_pending
from utils.pipeline_db import do_block, expect_updated_at, literal, plan_digest, raise_exception

TAILSCALE_CLI = os.environ.get("TAILSCALE_CLI", "/mnt/c/Program Files/Tailscale/tailscale.exe")
IDENTITY_TTL_SECONDS = 600
TEXT_LIMIT = 2000
# QA 结论写入 admin_audit_log（action manual_qa，target 为 offer），读取见 utils/qa_dashboard_data.py
REVIEW_ACTION = "manual_qa"
ADMIN_ID = "qa_dashboard"
REVIEW_STATUSES = ("retained", "pending")
# offer dict 里不属于 promo_offer_master 列的嵌套内容
NESTED_KEYS = frozenset({"items", "promotion", "membership", "promotion_active_offers", "review", "issues",
                         "qa_status", "membership_source_urls"})
STAMP_FORMAT = "%Y%m%dT%H%M%S%fZ"
# IP -> (读取时的 monotonic 时间, 登录名)
_identities: dict[str, tuple[float, str]] = {}


def identity(ip: str) -> str:
    """访问者的 Tailscale 登录名，按 IP 缓存 IDENTITY_TTL_SECONDS 秒。"""
    cached = _identities.get(ip)
    if cached and time.monotonic() - cached[0] < IDENTITY_TTL_SECONDS:
        return cached[1]
    done = subprocess.run([TAILSCALE_CLI, "whois", "--json", ip], capture_output=True, encoding="utf-8",
                          check=True, timeout=30)
    login = json.loads(done.stdout)["UserProfile"]["LoginName"]
    if not login:
        raise ValueError(f"tailscale_login_empty: {ip}")
    _identities[ip] = (time.monotonic(), login)
    return login


def _optional_text(value: str | None, label: str) -> str | None:
    if value is not None and len(value) > TEXT_LIMIT:
        raise ValueError(f"{label}_too_long: {len(value)} > {TEXT_LIMIT}")
    return (value or "").strip() or None


def _required_text(value: str | None, label: str) -> str:
    text = _optional_text(value, label)
    if text is None:
        raise ValueError(f"{label}_required")
    return text


def _offer_fields(offer: Mapping[str, Any]) -> dict[str, Any]:
    """offer 本身的字段：conditions 这类文本数组保留，嵌套对象与对象列表去掉。"""
    return {key: value for key, value in offer.items()
            if key not in NESTED_KEYS and not isinstance(value, dict)
            and not (isinstance(value, list) and any(isinstance(entry, dict) for entry in value))}


def _full_snapshot(offer: Mapping[str, Any], operator: str, reviewed_at: str) -> dict[str, Any]:
    return {"offer": _offer_fields(offer), "items": offer["items"], "operator": operator, "reviewed_at": reviewed_at}


def _review_statements(offer_id: int, snapshot: Mapping[str, Any], status: str, note: str,
                       operator: str) -> list[str]:
    """追加一条该 offer 的 manual_qa 结论到 admin_audit_log；看板以每条 offer 最新的一条为准。"""
    details = {"status": status, "note": note, "snapshot": snapshot}
    details_sql = literal(json.dumps(details, ensure_ascii=False, default=json_default)) + "::jsonb"
    return ["insert into public.admin_audit_log (admin_id, admin_email, action, target_type, target_id, details) "
            f"values ({literal(ADMIN_ID)}, {literal(operator)}, {literal(REVIEW_ACTION)}, 'promo_offer_master', "
            f"{literal(str(offer_id))}, {details_sql});"]


def _write_action(state_dir: Path, plan_id: str, summary: Mapping[str, Any], statements: list[str]) -> Path:
    sql_text = do_block(statements, declare=["v_count bigint"])
    plan = {**summary, "statements": statements}
    return write_pending(state_dir, plan_id, plan_digest(plan), summary, sql_text)


def submit_review(state_dir: Path, offer: dict, status: str, note: str | None, operator: str) -> Path:
    """记录人工复查结论（retained 保留，pending 待处理）；offer 或其 item 在读取之后有改动即整体回滚。"""
    if status not in REVIEW_STATUSES:
        raise ValueError(f"invalid_review_status: {status!r}")
    note = _optional_text(note, "note")
    if status == "pending" and note is None:
        raise ValueError("note_required")
    offer_id = int(offer["id"])
    statements = [expect_updated_at("promo_offer_master", "id", offer_id, str(offer["updated_at"]),
                                    f"promo_offer_master {offer_id}")]
    statements += [expect_updated_at("promo_offer_items", "offer_item_id", item["offer_item_id"],
                                     str(item["updated_at"]), f"promo_offer_items {item['offer_item_id']}")
                   for item in offer["items"]]
    reviewed_at = datetime.now(timezone.utc).isoformat()
    statements += _review_statements(offer_id, _full_snapshot(offer, operator, reviewed_at), status,
                                     operator if note is None else f"{operator}: {note}", operator)
    summary = {"action": "review", "offer_ids": [offer_id], "operator": operator, "note": note, "status": status}
    return _write_action(state_dir, f"qa_review_{offer_id}", summary, statements)


def submit_deactivate_offer(state_dir: Path, offer: dict, reason: str, operator: str) -> Path:
    """停用一条 offer，同一事务写入复查记录。"""
    reason = _required_text(reason, "reason")
    offer_id = int(offer["id"])
    correction = {"table": "promo_offer_master", "id": offer_id, "is_active": False,
                  "updated_at": offer["updated_at"], "reason": reason}
    reviewed_at = datetime.now(timezone.utc).isoformat()
    statements = row_corrections.statements(correction)
    statements += _review_statements(offer_id, _full_snapshot(offer, operator, reviewed_at), "inactive",
                                     f"{operator}: {reason}", operator)
    summary = {"action": "deactivate_offer", "offer_ids": [offer_id], "operator": operator, "note": reason}
    return _write_action(state_dir, f"qa_deactivate_offer_{offer_id}", summary, statements)


def submit_deactivate_promotion(state_dir: Path, offer: dict, reason: str, operator: str) -> Path:
    """停用 offer 所在的促销：先停用它的全部有效 offer，再停用促销，每条被停用的 offer 写入复查记录。"""
    reason = _required_text(reason, "reason")
    promotion = offer["promotion"]
    if promotion is None:
        raise ValueError(f"promotion_missing: offer {offer['id']}")
    promotion_id = int(promotion["promotion_id"])
    corrections = [{"table": "promo_offer_master", "id": int(row["id"]), "is_active": False,
                    "updated_at": row["updated_at"], "reason": reason} for row in offer["promotion_active_offers"]]
    corrections.append({"table": "clinic_promotions", "id": promotion_id, "is_active": False,
                        "updated_at": promotion["updated_at"], "reason": reason})
    reviewed_at = datetime.now(timezone.utc).isoformat()
    note = f"{operator}: 停用 promotion {promotion_id}：{reason}"
    statements, offer_ids = [], []
    for correction in row_corrections._ordered(corrections):
        statements += row_corrections.statements(correction)
        if correction["table"] != "promo_offer_master":
            continue
        offer_id = correction["id"]
        offer_ids.append(offer_id)
        if offer_id == int(offer["id"]):
            snapshot = _full_snapshot(offer, operator, reviewed_at)
        else:
            snapshot = {"offer": {"id": offer_id, "updated_at": correction["updated_at"]},
                        "operator": operator, "reviewed_at": reviewed_at}
        statements += _review_statements(offer_id, snapshot, "inactive", note, operator)
    summary = {"action": "deactivate_promotion", "offer_ids": offer_ids, "operator": operator, "note": reason,
               "promotion_id": promotion_id}
    return _write_action(state_dir, f"qa_deactivate_promotion_{promotion_id}", summary, statements)


def form_version(offer: Mapping[str, Any]) -> str:
    """详情页展示时的版本：offer、全部 item 与所属 promotion 的 updated_at。提交时与实时读取的版本不同即拒绝，
    审核人确认的内容与写入快照的内容一致。"""
    items = ",".join(f"{item['offer_item_id']}@{item['updated_at']}" for item in offer["items"])
    promotion = offer["promotion"]["updated_at"] if offer["promotion"] else ""
    return f"{offer['updated_at']}|{items}|{promotion}"


def recheck_allowed(offer: Mapping[str, Any]) -> bool:
    """复查请求走促销页面的事件处理；会员页面在那里只会被交给人工审阅（membership_source_requires_review）。"""
    memberships = [{"source_url": url} for url in offer["membership_source_urls"]]
    return (offer["promotion"] is not None and bool(offer["source_url"])
            and not is_membership_source(offer["source_url"], {"memberships": memberships}))


def submit_recheck(state_dir: Path, offer: dict, note: str | None, operator: str) -> Path:
    """写入一个复查请求；监控任务重新抓取来源页面并建复查事件后删除它。"""
    if not recheck_allowed(offer):
        raise ValueError(f"recheck_not_supported_for_membership_source: offer {offer['id']}")
    note = _optional_text(note, "note")
    # 无法归一化的来源地址会让监控每次运行都在读取该请求时终止，提交时即拒绝
    normalize_source_url(offer["source_url"])
    offer_id = int(offer["id"])
    requested = datetime.now(timezone.utc)
    path = Path(state_dir) / RECHECK_REQUEST_DIR / f"{requested.strftime(STAMP_FORMAT)}_{offer_id}.json"
    atomic_json(path, {"offer_id": offer_id, "source_url": offer["source_url"], "business_id": offer["business_id"],
                       "promotion_id": offer["promotion_id"], "membership_plan_id": offer["membership_plan_id"],
                       "note": note, "operator": operator, "requested_at": requested.isoformat()})
    return path


def _file_time(name: str) -> str:
    """文件名开头的 UTC 时间戳，ISO 格式。"""
    return datetime.strptime(name.split("_", 1)[0], STAMP_FORMAT).replace(tzinfo=timezone.utc).isoformat()


def action_status(state_dir: Path) -> dict[int, list[dict]]:
    """offer id -> 看板提交过的操作 [{kind, state, file, at, error}]，从新到旧。"""
    entries: dict[int, list[dict]] = {}
    directory = pending_dir(state_dir)
    for state, folder in (("pending", directory), ("applied", directory / APPLIED_DIR_NAME),
                          ("rejected", directory / REJECTED_DIR_NAME)):
        for path in folder.glob("*_qa_*.sql"):
            header = dict(line.split(": ", 1) for line in read_header(path) if ": " in line)
            error = None
            if state == "rejected":
                error_file = path.with_name(path.name + ".error.txt")
                # mark_rejected 先移动 SQL 文件、登记状态记录，之后才写错误原文，两步之间该文件还不存在
                error = error_file.read_text(encoding="utf-8") if error_file.exists() else None
            entry = {"kind": json.loads(header["action"]), "state": state, "file": path.name,
                     "at": _file_time(path.name), "error": error}
            for offer_id in json.loads(header["offer_ids"]):
                entries.setdefault(offer_id, []).append(entry)
    for path, request in manual_recheck_requests(state_dir):
        entries.setdefault(request["offer_id"], []).append(
            {"kind": "recheck", "state": "pending", "file": path.name, "at": _file_time(path.name), "error": None})
    for rows in entries.values():
        rows.sort(key=lambda row: row["at"], reverse=True)
    return entries


def has_pending(entries: list[dict]) -> bool:
    return any(entry["state"] == "pending" for entry in entries)
