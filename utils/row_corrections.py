from __future__ import annotations

from typing import Any, Mapping

from utils.pipeline_db import do_block, expect_updated_at, literal, plan_digest, raise_exception

# 表名 → 主键列；更正只改 is_active
KEYS = {"clinic_promotions": "promotion_id", "promo_offer_master": "id"}
SNAPSHOT_COLUMNS = {"clinic_promotions": "promotion_id, is_active, updated_at",
                    "promo_offer_master": "id, promotion_id, is_active, updated_at"}


def snapshot_tables(corrections: list[Mapping[str, Any]]) -> dict[str, tuple[str, str, str]]:
    tables = {}
    for table, key in KEYS.items():
        ids = sorted({int(c["id"]) for c in corrections if c["table"] == table})
        if ids:
            tables[table] = (table, SNAPSHOT_COLUMNS[table], f"{key} in ({','.join(map(str, ids))})")
    return tables


def build_plan(corrections: list[Mapping[str, Any]], snapshot: Mapping[str, list[dict[str, Any]]]) -> dict[str, Any]:
    """每条更正 {table, id, is_active, reason} 对照快照：行必须存在且当前状态与目标不同，记下 updated_at 供执行时核对。"""
    rows = {(table, row[KEYS[table]]): row for table in KEYS for row in snapshot.get(table, [])}
    planned = []
    for correction in corrections:
        table, key = correction["table"], int(correction["id"])
        if table not in KEYS:
            raise ValueError(f"unsupported_table: {table}")
        if not correction.get("reason"):
            raise ValueError(f"missing_reason: {table} {key}")
        # 目标状态必须是 JSON 布尔值："false" 这类字符串经 bool() 会变成 True
        if not isinstance(correction["is_active"], bool):
            raise ValueError(f"is_active_not_boolean: {table} {key}")
        row = rows.get((table, key))
        if row is None:
            raise ValueError(f"row_missing: {table} {key}")
        if row["is_active"] is correction["is_active"]:
            raise ValueError(f"already_in_target_state: {table} {key}")
        planned.append({"table": table, "id": key, "is_active": correction["is_active"],
                        "updated_at": row["updated_at"], "reason": correction["reason"]})
    return {"corrections": _ordered(planned)}


def _ordered(planned: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """停用时先停 offer 再停促销；启用时先启促销再启 offer（active offer 的父促销必须 active）。"""
    rank = {(False, "promo_offer_master"): 0, (False, "clinic_promotions"): 1,
            (True, "clinic_promotions"): 2, (True, "promo_offer_master"): 3}
    return sorted(planned, key=lambda c: (rank[(c["is_active"], c["table"])], c["id"]))


def statements(correction: Mapping[str, Any]) -> list[str]:
    table, key, target = correction["table"], correction["id"], correction["is_active"]
    column = KEYS[table]
    label = f"{table} {key}"
    return [expect_updated_at(table, column, key, str(correction["updated_at"]), label),
            f"update public.{table} set is_active = {literal(target)}, updated_at = now() "
            f"where {column} = {literal(key)} and is_active is distinct from {literal(target)};",
            "get diagnostics v_count = row_count;",
            f"if v_count <> 1 then {raise_exception('stale_plan: ' + label)} end if;"]


def render_apply(plan: Mapping[str, Any]) -> str:
    """全部更正在一个 DO 块里执行：任一行已被改动即整体回滚。"""
    corrections = plan["corrections"]
    header = (f"correct-rows apply\nplan sha256 {plan_digest(plan)}\n"
              f"deactivate {sum(not c['is_active'] for c in corrections)}, activate {sum(c['is_active'] for c in corrections)}")
    return do_block([s for c in corrections for s in statements(c)], declare=["v_count bigint"], header=header)
