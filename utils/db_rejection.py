# 解析数据库拒绝一个 pending SQL 文件时的错误原文：错误类别、是否由写入内容引起、对应 plan 中的哪一行。纯函数。
from __future__ import annotations

import json
import re

from pglast import ast, parse_sql

from utils.monitor_price_writer_plan import TABLES, TERMS, VARIABLE_PREFIX

SQLSTATE_LINE = re.compile(r"ERROR:\s+([0-9A-Z]{5}):\s+")
CONSTRAINT_NAME = re.compile(r'violates [a-z ]*constraint "([^"]+)"')
GUARD_PREFIX = re.compile(r"((?:item|promotion|offer|membership)_rejected:[a-z_]+|[a-z_]+)(?=:|$)")
# 这些 P0001 来自执行时机（证据过期、快照过期、序列落后），重新生成计划即可通过
TIMING_GUARDS = frozenset({"evidence_expired", "stale_before", "stale_plan", "sequence_lag"})
# 抽取结构或文案导致的内容拒绝：把报错原文送回模型再抽。过期活动、审阅拒绝、促销身份类拒绝不在此列。
EXTRACTION_GUARDS = frozenset({
    "batch_gate_failed",
    "idx_offer_items_unique_offer_service",
})
EXTRACTION_PREFIXES = ("item_rejected:", "offer_rejected:", "blanket_offer_rejected:")
NEVER_REEXTRACT_GUARDS = TIMING_GUARDS | {
    "review_rejected",
    "request_body_too_large",
    "pending_sql_already_applied",
    "promotion_rejected:expired_campaign",
}
# 消息里直接带表名与 plan 操作 id 的核对
ROW_GUARD = re.compile(r"(?:requested_fields_changed|unexpected_deactivation|ownership_changed): (\w+) (-?\d+)")
# CONTEXT 中紧邻写入 DO 块那一行的 SQL statement 是写入块自己执行的语句
DO_BLOCK_FRAME = '"\nPL/pgSQL function inline_code_block'
STATEMENT_MARK = 'SQL statement "'
WRITE_STATEMENT = re.compile(r"\s*(?:insert into|update)\s+public\.(?:" + "|".join(TABLES) + r")\b")


def parse(error_text: str) -> dict:
    """返回 {"sqlstate", "guard", "message", "context"}。错误原文是 {"error": {"message": ...}} 时取其中的 message，
    纯文本（人工审阅拒绝、请求过大）整段作为 message。"""
    text = error_text.strip()
    message = json.loads(text)["error"]["message"] if text.startswith("{") else text
    state = SQLSTATE_LINE.search(message)
    primary = message[state.end() if state else 0:].split("\n", 1)[0]
    constraint = CONSTRAINT_NAME.search(primary)
    prefix = GUARD_PREFIX.match(primary)
    guard = constraint[1] if constraint else prefix[1] if prefix else None
    context = message.partition("\nCONTEXT:")[2].strip()
    return {"sqlstate": state[1] if state else None, "guard": guard, "message": message, "context": context or None}


def is_content_rejection(parsed: dict) -> bool:
    """拒绝由写入内容引起：同一份 SQL 正文再次执行得到同一结果。"""
    if parsed["guard"] == "review_rejected":
        return True
    state = parsed["sqlstate"]
    if state is None:
        return False
    if state.startswith("23") or state == "42501":
        return True
    return state == "P0001" and parsed["guard"] not in TIMING_GUARDS


def is_extraction_guard(guard: str | None) -> bool:
    """是否属于抽取结构或文案类的核对名。"""
    text = guard or ""
    if not text or text in NEVER_REEXTRACT_GUARDS or text.startswith("promotion_rejected:"):
        return False
    if text in EXTRACTION_GUARDS or text.startswith(EXTRACTION_PREFIXES):
        return True
    return "idx_offer_items_unique" in text


def is_extraction_rejection(parsed: dict) -> bool:
    """拒绝由模型抽出的优惠结构或文案引起，应把报错原文送回模型再抽；不是内容拒绝或时机/审阅/过期活动拒绝时为 False。"""
    return is_content_rejection(parsed) and is_extraction_guard(parsed.get("guard"))


def localize(parsed: dict, plan: dict) -> dict:
    """在一个来源的 plan 中定位被拒的行，返回 {"scope": "offer"|"promotion"|"file", "operation_id", "offer_id"}。
    id 与 plan 一致：负数是本次新建的本地引用。错误消息里新建行的数字 id 是序列刚分配的值，plan 中没有，
    所以新建行按 CONTEXT 里的变量名定位。"""
    row = ROW_GUARD.search(parsed["message"])
    if row is None and parsed["guard"] == "batch_gate_failed":
        return _batch_check_location(parsed["message"], plan)
    target = (row[1], int(row[2])) if row else _statement_target(parsed["context"])
    if (parsed["guard"] or "").startswith("promotion_rejected:"):
        promotion = target[1] if target and target[0] == "clinic_promotions" else None
        return _location("promotion", promotion)
    if target is None or target[0] not in TABLES:
        return _location("file")
    table, operation_id = target
    if table == "clinic_promotions":
        return _location("promotion", operation_id)
    offer_id = _item_offer(plan, operation_id) if table == "promo_offer_items" else operation_id
    if offer_id is None:
        return _location("file")
    return _location("offer", operation_id, offer_id)


def _location(scope: str, operation_id: int | None = None, offer_id: int | None = None) -> dict:
    return {"scope": scope, "operation_id": operation_id, "offer_id": offer_id}


def _statement_target(context: str | None) -> tuple[str, int] | None:
    """写入块中失败语句写的 (表, plan 操作 id)；语句不是按主键写一行时返回 None。"""
    head, found, _ = (context or "").partition(DO_BLOCK_FRAME)
    start = head.rfind(STATEMENT_MARK)
    if not found or start < 0:
        return None
    statement = head[start + len(STATEMENT_MARK):]
    if not WRITE_STATEMENT.match(statement):
        return None
    node = parse_sql(statement)[0].stmt
    table = node.relation.relname
    key = TABLES[table][1]
    if isinstance(node, ast.InsertStmt):
        column = [target.name for target in node.cols].index(key)
        value = node.selectStmt.valuesLists[0][column]
    else:
        where = node.whereClause
        if not (isinstance(where, ast.A_Expr) and isinstance(where.lexpr, ast.ColumnRef)
                and where.lexpr.fields[-1].sval == key):
            return None
        value = where.rexpr
    operation_id = _operation_id(table, value)
    return None if operation_id is None else (table, operation_id)


def _operation_id(table: str, node) -> int | None:
    """字面量就是行 id；插入变量 v_offer_3 对应操作 id -3。Terms 以 offer 主键为身份，使用 offer 的变量。"""
    if isinstance(node, ast.A_Const) and isinstance(node.val, ast.Integer):
        return node.val.ival
    if isinstance(node, ast.ColumnRef):
        prefix = VARIABLE_PREFIX["promo_offer_master" if table == TERMS else table]
        variable = re.fullmatch(prefix + r"_(\d+)", node.fields[-1].sval)
        if variable:
            return -int(variable[1])
    return None


def _item_offer(plan: dict, item_id: int) -> int | None:
    """item 所属的 offer：新建 item 取操作值中的 offer_id，已有 item 取 before 行。"""
    for op in plan["operations"]:
        if op["table"] == "promo_offer_items" and op["id"] == item_id and "offer_id" in op["values"]:
            return op["values"]["offer_id"]
    return next((row["offer_id"] for row in plan["before"]["items"] if row["offer_item_id"] == item_id), None)


def _batch_check_location(message: str, plan: dict) -> dict:
    """batch_gate_failed 的结果行：先按已有 offer 的 id 匹配，新建 offer 按原文匹配。"""
    payload = message.partition("batch_gate_failed: ")[2].partition("\nCONTEXT:")[0]
    rows = [row for check in json.loads(payload).values() for row in check]
    # 操作值在前：同一原文同时出现在操作与 before 行时，本次写入的行优先
    offers = [(op["id"], op["values"].get("offer_raw_text")) for op in plan["operations"]
              if op["table"] == "promo_offer_master"]
    offers += [(row["id"], row.get("offer_raw_text")) for row in plan["before"]["offers"]]
    existing = {offer_id for offer_id, _ in offers if offer_id > 0}
    matches = [row["id"] for row in rows if row.get("id") in existing]
    matches += [offer_id for row in rows for offer_id, text in offers
                if text is not None and text == row.get("offer_raw_text")]
    if not matches:
        return _location("file")
    return _location("offer", matches[0], matches[0])
