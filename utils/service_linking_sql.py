# link-services 冻结计划按商家渲染为 DO 块；每个块结束前运行 AGENTS.md 的 blanket 检查。
from __future__ import annotations

import json
from typing import Any, Mapping

from utils.clinic_service_taxonomy import live_clinic_service_payload
from utils.pipeline_db import body_digest, do_block, literal, raise_exception
from utils.promo_offer_items_db import BLANKET_CHECK_SQL


def _json_literal(rows: list[list[Any]]) -> str:
    return literal(json.dumps(rows, ensure_ascii=False)) + "::jsonb"


def _create_service_statements(specs: list[dict[str, Any]]) -> list[str]:
    """逐个 service 规格：复用计划之后已出现的唯一同名行；没有则新建（regular_price 为 NULL），出现多行即视为计划过期。
    新建或复用的 service_id 按 create_key 记入 v_map。"""
    rows = []
    for spec in specs:
        payload = live_clinic_service_payload({
            "business_id": spec["business_id"], "service_name": spec["service_name"], "regular_price": None,
            "unit_type": spec["unit_type"], "source_url": spec["source_url"]})
        rows.append([spec["key"], payload["business_id"], payload["service_name"], payload.get("unit_type"),
                     payload.get("source_url")])
    return [
        "for r in select e->>0 as key, (e->>1)::bigint as business_id, e->>2 as service_name, e->>3 as unit_type, "
        f"e->>4 as source_url from jsonb_array_elements({_json_literal(rows)}) e loop",
        "select coalesce(array_agg(service_id), '{}'::bigint[]) into v_ids from public.clinic_services "
        "where business_id = r.business_id and service_name = r.service_name::clinic_service_name_enum;",
        "if cardinality(v_ids) > 1 then raise exception 'stale_plan: business % now has several % rows', "
        "r.business_id, r.service_name; "
        "elsif cardinality(v_ids) = 1 then v_service := v_ids[1]; "
        "else insert into public.clinic_services (business_id, service_name, regular_price, unit_type, source_url, "
        "updated_at) values (r.business_id, r.service_name::clinic_service_name_enum, NULL, r.unit_type, "
        "r.source_url, now()) returning service_id into v_service; end if;",
        "v_map := v_map || jsonb_build_object(r.key, v_service);",
        "end loop;",
    ]


def _fingerprint(service: str) -> str:
    """offer m 的身份指纹，item r.item_id 的 service_id 取 service：与数据库 fn_recompute_offer_fingerprint_from_items、
    fn_offer_items_signature 同一算式，归一与哈希直接调用数据库函数。"""
    return (
        "public.fn_build_offer_fingerprint(public.fn_offer_source_key(m.membership_plan_id, m.promotion_id, m.business_id), "
        "(select coalesce(string_agg(x.segment, '||' order by x.segment), 'no_items') from ("
        "select coalesce(o.sid::text, 'null_service') "
        "|| '|name:' || coalesce(nullif(public.fn_normalize_fingerprint_segment(o.item_name), ''), 'null_item') "
        "|| '|area:' || coalesce(nullif(public.fn_normalize_fingerprint_segment(s.service_area), ''), 'null_area') "
        "|| '|qty:' || coalesce(o.delivered_units::text, 'null_qty') as segment "
        f"from (select case when i.offer_item_id = r.item_id then {service} else i.service_id end as sid, "
        "i.item_name, i.delivered_units from public.promo_offer_items i where i.offer_id = m.id) o "
        "left join public.clinic_services s on s.service_id = o.sid) x) "
        "|| '|new_customer:' || coalesce(m.is_new_customer_required::text, 'null') "
        "|| '|conditions:' || coalesce(array_to_string(m.conditions, '||'), ''), "
        "m.discount_price, m.discount_amount, m.discount_percent)")


def _duplicate_statements(service: str) -> list[str]:
    """item r.item_id 改为 service 之后，所属的有效 offer 与另一条有效 offer 内容完全相同时（新指纹等于对方存储的指纹，
    即唯一索引 idx_promo_offer_active_fingerprint 的比较），按 AGENTS.md「完全重复的 Offer 保留最小 ID」停用 ID 较大的一条，
    再写入 item。存储的指纹可能早于条件等字段的修改，不与重算值比较；不替换 service 时本算式必须等于数据库函数的结果。"""
    return [
        "select m.id, public.fn_build_offer_fingerprint(public.fn_offer_source_key(m.membership_plan_id, m.promotion_id, "
        "m.business_id), public.fn_offer_items_signature(m.id) "
        "|| '|new_customer:' || coalesce(m.is_new_customer_required::text, 'null') "
        "|| '|conditions:' || coalesce(array_to_string(m.conditions, '||'), ''), "
        f"m.discount_price, m.discount_amount, m.discount_percent), {_fingerprint('i.service_id')}, {_fingerprint(service)} "
        "into v_offer, v_fingerprint, v_current, v_next from public.promo_offer_master m "
        "where m.id = (select offer_id from public.promo_offer_items where offer_item_id = r.item_id) and m.is_active;",
        "if v_offer is not null then",
        "if v_current is distinct from v_fingerprint then raise exception "
        "'fingerprint_formula_drift: offer % database formula %, link-services computes %', "
        "v_offer, v_fingerprint, v_current; end if;",
        "select id into v_duplicate from public.promo_offer_master "
        "where is_active and offer_fingerprint = v_next and id <> v_offer;",
        "if v_duplicate is not null then",
        "update public.promo_offer_master set is_active = false, updated_at = now() "
        "where id = greatest(v_offer, v_duplicate);",
        "v_deactivated := v_deactivated || greatest(v_offer, v_duplicate);",
        "end if;",
        "end if;",
    ]


def _restore_statements() -> list[str]:
    """同一 offer 的多个 item 依次修改时，中途可能与另一 offer 暂时相同而被停用（唯一索引不允许两条有效 offer 同时持有
    同一指纹）。全部修改完成后按 ID 升序复查：存储的指纹（item 与 is_active 的触发器保持最新）不再与任何有效 offer
    相同的重新激活，仍相同的保持停用，记入 v_kept。"""
    return [
        "foreach v_id in array array(select distinct x from unnest(v_deactivated) x order by x) loop",
        "if exists (select 1 from public.promo_offer_master o, public.promo_offer_master d "
        "where d.id = v_id and o.is_active and o.offer_fingerprint = d.offer_fingerprint and o.id <> v_id) "
        "then v_kept := v_kept || v_id; "
        "else update public.promo_offer_master set is_active = true, updated_at = now() where id = v_id; end if;",
        "end loop;",
    ]


def _link_statements(entries: list[dict[str, Any]]) -> list[str]:
    """逐条关联：只更新 service_id 仍等于计划时的值（待关联为空，重新判定为原服务）且服务属于同一商家的 item，
    恰好 1 行。已有 service 以数字 id 给出，新建的以 create_key 给出（从 v_map 取）。"""
    rows = [[entry["offer_item_id"],
             str(entry["service_id"]) if entry["action"] == "link" else entry["create_key"],
             entry.get("current_service_id")] for entry in entries]
    return [
        "for r in select (e->>0)::bigint as item_id, e->>1 as ref, (e->>2)::bigint as current_id "
        f"from jsonb_array_elements({_json_literal(rows)}) e loop",
        "v_ref := case when r.ref ~ '^[0-9]+$' then r.ref::bigint else (v_map->>r.ref)::bigint end;",
        *_duplicate_statements("v_ref"),
        "update public.promo_offer_items i set service_id = v_ref, updated_at = now() "
        "from public.promo_offer_master m, public.clinic_services s "
        "where i.offer_item_id = r.item_id and i.service_id is not distinct from r.current_id and m.id = i.offer_id "
        "and s.service_id = v_ref and s.business_id = m.business_id;",
        "get diagnostics v_count = row_count;",
        "if v_count <> 1 then raise exception 'stale_plan: item % cannot be linked to its service', r.item_id; end if;",
        "end loop;",
    ]


def _unlink_statements(entries: list[dict[str, Any]]) -> list[str]:
    """重新判定判不出服务的 item：service_id 仍为原服务时置 NULL，恰好 1 行。"""
    rows = [[entry["offer_item_id"], entry["current_service_id"]] for entry in entries]
    return [
        "for r in select (e->>0)::bigint as item_id, (e->>1)::bigint as current_id "
        f"from jsonb_array_elements({_json_literal(rows)}) e loop",
        *_duplicate_statements("null::bigint"),
        "update public.promo_offer_items i set service_id = null, updated_at = now() "
        "where i.offer_item_id = r.item_id and i.service_id = r.current_id;",
        "get diagnostics v_count = row_count;",
        "if v_count <> 1 then raise exception 'stale_plan: item % no longer has its planned service', r.item_id; end if;",
        "end loop;",
    ]


def render_apply(plan: Mapping[str, Any]) -> dict[int, str]:
    """有关联或置空动作的 item 按商家分组，返回 {business_id: sql}，每个 DO 块是独立事务；
    同一商家新建的 service 与关联它们的 item 在同一个块内。"""
    by_business: dict[int, list[dict[str, Any]]] = {}
    for entry in plan["items"]:
        if entry["action"] in ("link", "create_and_link", "unlink"):
            by_business.setdefault(entry["business_id"], []).append(entry)
    return {business_id: _business_block(entries, plan["services_to_create"])
            for business_id, entries in by_business.items()}


def _business_block(items: list[dict[str, Any]], services_to_create: list[dict[str, Any]]) -> str:
    """一个商家的写入渲染为单个 DO 块；任一 item 已变化或 blanket 检查非零即整体回滚。"""
    statements: list[str] = []
    declare = ["v_count bigint", "v_ids bigint[]", "v_service bigint", "v_ref bigint", "v_map jsonb := '{}'::jsonb",
               "v_offer bigint", "v_duplicate bigint", "v_fingerprint text", "v_current text", "v_next text",
               "v_deactivated bigint[] := '{}'::bigint[]", "v_kept bigint[] := '{}'::bigint[]", "v_id bigint",
               "r record"]
    used_keys = {i["create_key"] for i in items if i["action"] == "create_and_link"}
    specs = [spec for spec in services_to_create if spec["key"] in used_keys]
    if specs:
        statements.extend(_create_service_statements(specs))
    entries = [entry for entry in items if entry["action"] in ("link", "create_and_link")]
    if entries:
        statements.extend(_link_statements(entries))
    unlinks = [entry for entry in items if entry["action"] == "unlink"]
    if unlinks:
        statements.extend(_unlink_statements(unlinks))
    linked = [entry["offer_item_id"] for entry in entries]
    # 本批 blanket 检查：AGENTS.md 的查询原文，只检查本批关联的 item
    statements.append(
        f"select count(*) into v_count from ({BLANKET_CHECK_SQL.strip()}\n"
        f"  and i.offer_item_id = any({literal(linked)}::bigint[])) blanket_rows;")
    statements.append(f"if v_count <> 0 then {raise_exception('blanket_check_failed: linked items under blanket offers')} end if;")
    statements.extend(_restore_statements())
    statements.append("raise notice 'duplicate offers deactivated: %', v_kept;")
    header = (f"link-services apply\nplan sha256 {body_digest(statements, declare)}\n"
              f"links {len(linked)}, unlinks {len(unlinks)}, services {len(specs)}")
    return do_block(statements, declare=declare, header=header)
