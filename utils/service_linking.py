# 从 offer 识别 service，回填 clinic_services 与 promo_offer_items.service_id（标准流程第 6 段）。
# 由快照生成冻结计划；渲染见 utils/service_linking_sql.py。
from __future__ import annotations

import json
from collections import defaultdict
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Mapping

from utils.clinic_service_taxonomy import SERVICE_NAME_ENUM_VALUES, _normalized_name
from utils.offer_purchase_semantics import service_supported_by_source
from utils.pipeline_db import SERVICE_NAME_ENUM_SNAPSHOT, literal
from utils.promo_offer_items_db import is_blanket_offer_text
from utils.service_mapping_confirmations import confirmed_mappings
from utils.service_price_guard import normalize_source_url
from utils.service_recognition import (
    LLM_MULTIPLE,
    LLM_NONE,
    SUBSUMED_BY,
    LlmServiceResolver,
    StructuredClient,
    item_unit_type,
    prefetch_recognition,
    recognize_deterministic,
)

def snapshot_tables(business_ids: list[int] | None = None) -> dict[str, tuple[str, str, str]]:
    """快照表定义；给出 business_ids 时只读取这些商家的 offer、item、service 与来源（只处理这些商家）。"""
    where = "true" if not business_ids else f"business_id = any({literal(sorted(set(business_ids)))}::bigint[])"
    offer_ids = f"offer_id in (select id from public.promo_offer_master where {where})"
    return {
        "items": ("promo_offer_items", "offer_item_id, offer_id, item_name, service_id, delivered_units, unit_price",
                  "true" if not business_ids else offer_ids),
        "offers": ("promo_offer_master", "id, business_id, offer_raw_text, promotion_id, membership_plan_id, "
                   "is_package, discount_price", where),
        "services": ("clinic_services", "service_id, business_id, service_name::text as service_name, unit_type, "
                     "service_area", where),
        "promotions": ("clinic_promotions", "promotion_id, source_url", where),
        "memberships": ("clinic_memberships", "plan_id, source_url", where),
        "enums": SERVICE_NAME_ENUM_SNAPSHOT,
    }


SNAPSHOT_TABLES = snapshot_tables()


def match_service_row(rows: list[dict[str, Any]], unit_type: str | None, text: Any) -> tuple[str, dict[str, Any] | None]:
    """在同商家同 service_name 的行中唯一匹配：none / one / ambiguous。"""
    if not rows:
        return "none", None
    if len(rows) == 1:
        return "one", rows[0]
    if unit_type is not None:
        by_unit = [row for row in rows if row.get("unit_type") == unit_type]
        if len(by_unit) == 1:
            return "one", by_unit[0]
    normalized = _normalized_name(text)
    by_area = [row for row in rows if row.get("service_area") and _normalized_name(row["service_area"]) in normalized]
    if len(by_area) == 1:
        return "one", by_area[0]
    return "ambiguous", None


def price_invariant_ok(offer: dict[str, Any], item: dict[str, Any], item_count: int) -> bool:
    """数据库延迟约束：非 package 单 item offer 的 discount_price 必须等于 unit_price * 数量。"""
    if offer.get("is_package") or item_count != 1 or offer.get("discount_price") is None:
        return True
    if item.get("unit_price") is None:
        return False
    quantity = item.get("delivered_units")
    quantity = Decimal(1) if quantity is None else Decimal(str(quantity))
    return round(Decimal(str(item["unit_price"])) * quantity, 2) == round(Decimal(str(offer["discount_price"])), 2)


def build_plan_from_rows(*, items: list[dict[str, Any]], offers: list[dict[str, Any]],
                         services: list[dict[str, Any]], promotions: list[dict[str, Any]],
                         memberships: list[dict[str, Any]], enum_values: list[str],
                         resolver: LlmServiceResolver | None, relink_ids: frozenset[int] = frozenset()
                         ) -> dict[str, Any]:
    """待关联的 item（service_id 为空）与 quality 交来重新判定的已关联 item（relink_ids）走同一套判定。"""
    if set(enum_values) != set(SERVICE_NAME_ENUM_VALUES):
        raise RuntimeError("enum_mismatch: clinic_service_name_enum differs from SERVICE_NAME_ENUM_VALUES")
    offer_by_id = {offer["id"]: offer for offer in offers}
    items_by_offer: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for item in items:
        items_by_offer[item["offer_id"]].append(item)
    source_urls = {("promotion", p["promotion_id"]): p["source_url"] for p in promotions}
    source_urls.update({("membership", m["plan_id"]): m["source_url"] for m in memberships})
    rows_by_key: dict[tuple[int, str], list[dict[str, Any]]] = defaultdict(list)
    for service in services:
        rows_by_key[(service["business_id"], service["service_name"])].append(dict(service))
    service_names = {service["service_id"]: service["service_name"] for service in services}

    pending = sorted((i for i in items if i["service_id"] is None or i["offer_item_id"] in relink_ids),
                     key=lambda i: i["offer_item_id"])
    decisions: dict[int, dict[str, Any]] = {}
    llm_requests = []
    recognition = {item["offer_item_id"]: {
        "item_name": item["item_name"], "offer_raw_text": offer_by_id[item["offer_id"]]["offer_raw_text"] or "",
        "quantity": item["delivered_units"], "sibling_count": len(items_by_offer[item["offer_id"]]),
        "is_package": bool(offer_by_id[item["offer_id"]].get("is_package"))}
        for item in pending if not is_blanket_offer_text(offer_by_id[item["offer_id"]]["offer_raw_text"])}
    prefetch_recognition(list(recognition.values()))
    for item in pending:
        offer = offer_by_id[item["offer_id"]]
        if item["offer_item_id"] not in recognition:
            decisions[item["offer_item_id"]] = {"service_name": None, "basis": "blanket", "reason": "blanket_offer"}
            continue
        decision = recognize_deterministic(**recognition[item["offer_item_id"]])
        decisions[item["offer_item_id"]] = decision
        if decision["basis"] == "needs_llm":
            llm_requests.append({"index": item["offer_item_id"], "item_name": item["item_name"],
                                 "offer_raw_text": offer["offer_raw_text"]})
    if llm_requests:
        if resolver is None:
            raise RuntimeError("llm_required: items need LLM recognition but no resolver was provided")
        for index, answer in resolver.resolve(llm_requests).items():
            if answer == LLM_NONE:
                decisions[index] = {"service_name": None, "basis": "unresolved", "reason": "llm_none"}
            elif answer == LLM_MULTIPLE:
                decisions[index] = {"service_name": None, "basis": "unresolved", "reason": "llm_multiple_services"}
            elif answer not in resolver.enum_values:
                # 枚举外的服务名不写入：与 NONE 一样保持未关联，原因里留下模型的答案，后续由 relink 处理
                decisions[index] = {"service_name": None, "basis": "unresolved", "reason": f"llm_outside_enum:{answer}"}
            else:
                decisions[index] = {"service_name": answer, "basis": "llm", "reason": "llm"}
        for item in pending:
            current_name = service_names.get(item["service_id"])
            answer = decisions[item["offer_item_id"]]["service_name"]
            # 已有通用服务映射只在页面写出品牌时改为该品牌（Neurotoxin → Botox 需要原文出现 Botox）
            if (answer in SUBSUMED_BY.get(current_name, ())
                    and not service_supported_by_source(answer, offer_by_id[item["offer_id"]]["offer_raw_text"])):
                decisions[item["offer_item_id"]] = {"service_name": current_name, "basis": "llm",
                                                    "reason": "brand_not_named"}

    to_create: dict[tuple[int, str, str | None], dict[str, Any]] = {}
    # 重新判定中的 item 不占用其当前服务
    taken: dict[int, set[tuple[Any, ...]]] = {
        offer_id: {("id", i["service_id"]) for i in offer_items
                   if i["service_id"] is not None and i["offer_item_id"] not in relink_ids}
        for offer_id, offer_items in items_by_offer.items()}
    plan_items = []
    for item in pending:
        decision = decisions[item["offer_item_id"]]
        offer = offer_by_id[item["offer_id"]]
        business_id = offer["business_id"]
        current = item["service_id"]
        entry = {"offer_item_id": item["offer_item_id"], "offer_id": item["offer_id"], "business_id": business_id,
                 "item_name": item["item_name"], "recognized": decision["service_name"],
                 "basis": decision["basis"], "reason": decision["reason"], "action": "unresolved",
                 "service_id": None, "create_key": None, "current_service_id": current}
        if decision.get("candidates"):
            entry["candidates"] = decision["candidates"]
        plan_items.append(entry)
        name = decision["service_name"]
        if current is not None and name == service_names[current] and ("id", current) not in taken[item["offer_id"]]:
            # 判定与现有映射一致：保留，不写库
            taken[item["offer_id"]].add(("id", current))
            entry.update(action="keep", service_id=current)
            continue
        if not price_invariant_ok(offer, item, len(items_by_offer[item["offer_id"]])):
            if name is not None or current is not None:
                entry["reason"] = "price_invariant_would_fail"
            continue
        if current is not None:
            # 现有映射未被确认：先记为置 NULL，下面判出可用的另一服务时改为关联
            entry["action"] = "unlink"
        if name is None:
            continue
        unit_type = item_unit_type(item["item_name"])
        kind, row = match_service_row(rows_by_key[(business_id, name)], unit_type, item["item_name"])
        if kind == "ambiguous":
            entry["reason"] = "multiple_service_rows"
            continue
        if kind == "one":
            token = ("id", row["service_id"]) if row.get("service_id") is not None else ("new", row["create_key"])
            action_fields = ({"action": "link", "service_id": row["service_id"]} if row.get("service_id") is not None
                             else {"action": "create_and_link", "create_key": row["create_key"]})
        else:
            source_url = normalize_source_url(source_urls.get(
                ("promotion", offer["promotion_id"]) if offer.get("promotion_id") is not None
                else ("membership", offer.get("membership_plan_id"))) or "")
            if not source_url:
                entry["reason"] = "no_source_url"
                continue
            key = f"{business_id}:{name}:{unit_type}"
            to_create[(business_id, name, unit_type)] = {
                "key": key, "business_id": business_id, "service_name": name,
                "regular_price": None, "unit_type": unit_type, "source_url": source_url}
            virtual = {"service_id": None, "create_key": key, "unit_type": unit_type, "service_area": None}
            rows_by_key[(business_id, name)].append(virtual)
            token = ("new", key)
            action_fields = {"action": "create_and_link", "create_key": key}
        if token in taken[item["offer_id"]]:
            entry["reason"] = "duplicate_service_in_offer"
            continue
        taken[item["offer_id"]].add(token)
        entry.update(action_fields)
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "counts": {action: sum(1 for e in plan_items if e["action"] == action)
                   for action in ("link", "create_and_link", "unresolved", "keep", "unlink")},
        "services_to_create": list(to_create.values()),
        "items": plan_items,
        "confirmed_mappings": confirmed_mappings(plan_items, {i["offer_item_id"]: i for i in items}, offer_by_id),
    }


def build_plan(snapshot: Mapping[str, list[dict[str, Any]]], client: StructuredClient | None,
               relink_ids: frozenset[int] = frozenset()) -> dict[str, Any]:
    enum_values = [row["enumlabel"] for row in sorted(snapshot["enums"], key=lambda row: row["enumsortorder"])]
    resolver = LlmServiceResolver(client, enum_values) if client is not None else None
    return build_plan_from_rows(
        items=snapshot["items"], offers=snapshot["offers"], services=snapshot["services"],
        promotions=snapshot["promotions"], memberships=snapshot["memberships"],
        enum_values=enum_values, resolver=resolver, relink_ids=relink_ids)


def dump_plan(plan: dict[str, Any]) -> str:
    return json.dumps(plan, ensure_ascii=False, indent=2, default=str)
