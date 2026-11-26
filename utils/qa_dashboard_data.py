from __future__ import annotations

import threading
import time
from collections import defaultdict
from datetime import date, datetime, timezone
from pathlib import Path

from utils.monitor_database_snapshot import run_read_only
from utils.pipeline_db import literal
from utils.state_db import latest_record

# 看板的 QA 结论是 admin_audit_log 中 action 为 manual_qa 的记录，每条 offer 以最新一条为准
REVIEW_ACTION = "manual_qa"
# 复核记录的 status → 看板的 qa_status，表外的值原样使用
REVIEW_STATUSES = {"retained": "passed", "pending": "problem", "inactive": "deactivated"}
NEEDS_REVIEW = ("unreviewed", "stale")
OFFER_NUMBERS = ("regular_price", "discount_price", "discount_percent", "discount_amount")
ITEM_NUMBERS = ("delivered_units", "unit_price")
ISSUE_KEYS = ("rule", "table", "id", "reason", "status")

LIST_COLUMNS = f"""
    o.id, o.business_id, b.name as business_name, b.city,
    o.promotion_id, p.promotion_title, o.membership_plan_id, m.membership_name,
    coalesce(p.source_url, m.source_url) as source_url,
    o.offer_raw_text, o.regular_price, o.discount_price, o.discount_percent, o.discount_amount,
    o.price_model, o.is_active, o.is_membership_required, o.is_new_customer_required, o.conditions,
    o.created_at, o.updated_at,
    coalesce((
        select json_agg(json_build_object(
            'offer_item_id', i.offer_item_id, 'item_name', i.item_name, 'service_id', i.service_id,
            'service_name', s.service_name, 'service_category', s.service_category,
            'delivered_units', i.delivered_units, 'unit_price', i.unit_price, 'updated_at', i.updated_at)
            order by i.offer_item_id)
        from public.promo_offer_items i
        left join public.clinic_services s on s.service_id = i.service_id
        where i.offer_id = o.id), '[]'::json) as items,
    (select json_build_object(
            'status', r.details->>'status', 'resolution_note', r.details->>'note', 'resolved_at', r.created_at,
            'updated_at', r.created_at, 'snapshot', r.details->'snapshot')
        from public.admin_audit_log r
        where r.action = {literal(REVIEW_ACTION)} and r.target_type = 'promo_offer_master'
          and r.target_id = o.id::text
        order by r.created_at desc limit 1) as review"""

DETAIL_COLUMNS = """
    case when p.promotion_id is not null then json_build_object(
        'promotion_id', p.promotion_id, 'promotion_title', p.promotion_title, 'source_url', p.source_url,
        'campaign_start_date', p.campaign_start_date, 'campaign_end_date', p.campaign_end_date,
        'is_active', p.is_active, 'promotion_content', p.promotion_content, 'updated_at', p.updated_at)
    end as promotion,
    case when m.plan_id is not null then json_build_object(
        'plan_id', m.plan_id, 'membership_name', m.membership_name, 'membership_price', m.membership_price,
        'billing_period', m.billing_period, 'source_url', m.source_url, 'updated_at', m.updated_at)
    end as membership,
    coalesce((
        select json_agg(json_build_object('id', a.id, 'updated_at', a.updated_at) order by a.id)
        from public.promo_offer_master a
        where a.promotion_id = o.promotion_id and a.is_active), '[]'::json) as promotion_active_offers,
    coalesce((
        select json_agg(c.source_url order by c.plan_id)
        from public.clinic_memberships c
        where c.business_id = o.business_id and c.source_url is not null), '[]'::json) as membership_source_urls"""


def _offer_query(columns: str, condition: str) -> str:
    # 整行在数据库里转成 JSON：时间字段与 items、review 内的时间格式一致，保留微秒
    return f"""select to_json(t) as offer from (
select {columns}
from public.promo_offer_master o
left join public.master_business_info b on b.business_id = o.business_id
left join public.clinic_promotions p on p.promotion_id = o.promotion_id
left join public.clinic_memberships m on m.plan_id = o.membership_plan_id
where {condition}
) t;"""


def offer_list_query(include_inactive: bool) -> str:
    return _offer_query(LIST_COLUMNS, "true" if include_inactive else "o.is_active")


def offer_detail_query(offer_id: int) -> str:
    return _offer_query(f"{LIST_COLUMNS},{DETAIL_COLUMNS}", f"o.id = {literal(offer_id)}")


def parse_timestamp(value: str) -> datetime:
    stamp = datetime.fromisoformat(value)
    if stamp.tzinfo is None:
        raise ValueError(f"timestamp_without_timezone: {value}")
    return stamp


def _item_versions(items: list[dict]) -> dict[int, datetime]:
    return {item["offer_item_id"]: parse_timestamp(item["updated_at"]) for item in items}


def qa_status(offer: dict) -> str:
    """复核之后 offer 或它的 item 有任何变化（含增删 item）即为 stale。"""
    review = offer["review"]
    if review is None:
        return "unreviewed"
    # 看板停用的 offer：停用与结论记录在同一事务里，updated_at 与记录时间都是该事务的 now()；
    # 之后 offer 或任一 item 再有改动（含重新启用）即需要重新核对
    if review["status"] == "inactive":
        recorded = parse_timestamp(review["resolved_at"])
        changed = offer["is_active"] or parse_timestamp(offer["updated_at"]) > recorded or any(
            stamp > recorded for stamp in _item_versions(offer["items"]).values())
        return "stale" if changed else "deactivated"
    reviewed = review["snapshot"]
    if (parse_timestamp(reviewed["offer"]["updated_at"]) != parse_timestamp(offer["updated_at"])
            or _item_versions(reviewed["items"]) != _item_versions(offer["items"])):
        return "stale"
    return REVIEW_STATUSES.get(review["status"], review["status"])


def attach_issues(offers: list[dict], report: dict | None) -> list[dict]:
    """返回带 issues 键的新 offer 列表；report 为 data_quality_report 记录正文。"""
    found = defaultdict(list)
    for issue in [] if report is None else report["issues"]:
        found[(issue["table"], issue["id"])].append({key: issue[key] for key in ISSUE_KEYS})
    attached = []
    for offer in offers:
        keys = [("promo_offer_master", offer["id"]),
                *(("promo_offer_items", item["offer_item_id"]) for item in offer["items"]),
                ("clinic_promotions", offer["promotion_id"]),
                ("clinic_memberships", offer["membership_plan_id"])]
        attached.append({**offer, "issues": [issue for key in keys for issue in found.get(key, [])]})
    return attached


def _number(value) -> float | None:
    return None if value is None else float(value)


def _typed_offer(row: dict) -> dict:
    offer = {**row, **{key: _number(row[key]) for key in OFFER_NUMBERS}}
    offer["items"] = [{**item, **{key: _number(item[key]) for key in ITEM_NUMBERS}} for item in row["items"]]
    if offer.get("membership") is not None:
        offer["membership"] = {**offer["membership"],
                               "membership_price": _number(offer["membership"]["membership_price"])}
    offer["qa_status"] = qa_status(offer)
    return offer


class OfferStore:
    """看板读取 offer：列表按 include_inactive 分别缓存 ttl 秒，单条实时查询。"""

    def __init__(self, state_dir: Path, ttl: float = 60.0) -> None:
        self.state_dir = Path(state_dir)
        self.ttl = ttl
        self._cache: dict[bool, tuple[float, list[dict]]] = {}
        # 查询期间持锁：invalidate 在进行中的查询写入缓存之后清空，写操作之前读到的数据不会留在缓存里
        self._lock = threading.Lock()

    def offers(self, include_inactive: bool = False) -> list[dict]:
        with self._lock:
            cached = self._cache.get(include_inactive)
            if cached is None or time.monotonic() - cached[0] >= self.ttl:
                loaded = self._load(offer_list_query(include_inactive))
                cached = self._cache[include_inactive] = (time.monotonic(), loaded)
            return list(cached[1])

    def offer(self, offer_id: int) -> dict | None:
        found = self._load(offer_detail_query(offer_id))
        return found[0] if found else None

    def invalidate(self) -> None:
        with self._lock:
            self._cache.clear()

    def _load(self, query: str) -> list[dict]:
        offers = [_typed_offer(row["offer"]) for row in run_read_only(query)]
        return attach_issues(offers, latest_record(self.state_dir, "data_quality_report"))


def filter_offers(offers: list[dict], *, business: str | None = None, city: str | None = None,
                  category: str | None = None, price_model: str | None = None, qa_status: str | None = None,
                  has_issue: bool | None = None, updated_since: date | None = None) -> list[dict]:
    """按条件筛选；待复核（unreviewed、stale）在前，组内按 updated_at、id 降序。updated_since 按 UTC 日期比较。"""
    def matches(offer: dict) -> bool:
        if business is not None and not (business.casefold() in (offer["business_name"] or "").casefold()
                                         or business == str(offer["business_id"])):
            return False
        if city is not None and offer["city"] != city:
            return False
        if category is not None and all(item["service_category"] != category for item in offer["items"]):
            return False
        if price_model is not None and offer["price_model"] != price_model:
            return False
        if qa_status is not None and offer["qa_status"] != qa_status:
            return False
        if has_issue is not None and bool(offer["issues"]) != has_issue:
            return False
        return (updated_since is None
                or parse_timestamp(offer["updated_at"]).astimezone(timezone.utc).date() >= updated_since)

    return sorted((offer for offer in offers if matches(offer)), reverse=True,
                  key=lambda o: (o["qa_status"] in NEEDS_REVIEW, parse_timestamp(o["updated_at"]), o["id"]))


def facet_values(offers: list[dict]) -> dict:
    return {
        "cities": sorted({offer["city"] for offer in offers if offer["city"] is not None}),
        "categories": sorted({item["service_category"] for offer in offers for item in offer["items"]
                              if item["service_category"] is not None}),
        "price_models": sorted({offer["price_model"] for offer in offers if offer["price_model"] is not None}),
    }
