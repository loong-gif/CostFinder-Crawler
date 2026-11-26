# 无写入、不读时钟：调用方提供 source graph 与当前页面证据。
# 负数 ID 是各表内的局部引用，由加锁的 writer 解析。
# review 计划不含任何操作；ready 计划可带 warnings，warnings 会阻止移除。
# is_offer_extracted 由数据库 trigger 根据关联 offer 推导。
from __future__ import annotations

from copy import deepcopy
import re
from typing import Sequence
from urllib.parse import urlparse

from utils.offer_fingerprint import normalize_url
from utils.monitor_price_writer_plan import WriterError, normalize_source_url
from utils.monitor_rendered_browser import BREAKPOINT_NAMES
from utils.promo_offer_items_db import is_blanket_offer_text
from utils.offer_purchase_semantics import new_customer_tier_merge_patch
from utils.monitor_price_plan_campaign import _campaign, _campaign_key, _date
from utils.monitor_price_plan_common import (
    ITEMS, OFFERS, PROMOTIONS, TERMS, _Review, _id, _raw_identity, _service_name_key, _text,
)
from utils.monitor_price_plan_empty import without_offers_verified as page_without_offers
from utils.monitor_price_plan_expected import collect_expected_offers
from utils.monitor_price_plan_identity import (
    _catalog_items, _identity, _nullable_item_match, _offer_match_key,
    check_protected_rows, identical_offers, match_existing_item, select_existing_promotion,
)
from utils.monitor_price_plan_promotion import promotion_values
from utils.offer_stage_spec import BENIGN_REASONS
from utils.monitor_price_plan_offer import _term_values
from utils.offer_stage_sql import _activatable
from utils.monitor_price_plan_variant import _check_variant_reconciliation


def build_plan(source: dict, graph: dict, evidence: dict, protections: dict, rejected: Sequence[dict] = ()) -> dict:
    """Build a reviewable plan without mutating any argument or database.

    Source-wide ambiguity, invalid relationships,
    and touched protected rows block every operation. Bad/image-only offer
    evidence instead permits validated additive work and inhibits all removal.
    rejected 是数据库拒过的写入 {scope, offer_key, offer_id}：命中的 offer 与促销内容不再提交。
    """
    plan = {"schema_version": 1, "status": "ready", "source": deepcopy(source),
            "before": deepcopy(graph), "operations": [], "review": [], "notes": [],
            "evidence_summary": {"complete": evidence.get("complete") is True,
                                 "accessible": evidence.get("accessible") is True}}
    if evidence.get("image_policy") is not None:
        plan["image_policy"] = deepcopy(evidence["image_policy"])
        plan["image_retry_reason"] = evidence.get("image_retry_reason")
    operations = plan["operations"]
    next_ids = {PROMOTIONS: -1, OFFERS: -1, ITEMS: -1}
    rejected_offers = [r for r in rejected if r["scope"] == "offer"]
    rejected_keys = {r["offer_key"] for r in rejected_offers if r["offer_key"]}
    # 负数是旧计划里新建行的局部编号，只有已有行的 ID 能跨计划识别
    rejected_ids = {r["offer_id"] for r in rejected_offers if r["offer_id"] and r["offer_id"] > 0}
    promotion_rejected = any(r["scope"] == "promotion" for r in rejected)

    def emit(table: str, values: dict, existing: dict | None = None) -> int:
        # 数据库拒过的已有 offer 连同它的 item 与条款都不写
        offer_id = (existing or {}).get("id") if table == OFFERS else values.get("offer_id")
        if offer_id in rejected_ids:
            return offer_id
        pk = ("promotion_id" if table == PROMOTIONS else "offer_item_id" if table == ITEMS
              else "offer_id" if table == TERMS else "id")
        if existing is None:
            row_id = values["offer_id"] if table == TERMS else next_ids[table]
            if table != TERMS:
                next_ids[table] -= 1
            operations.append({"table": table, "action": "insert", "id": row_id, "values": values})
        else:
            row_id = existing[pk]
            changes = {k: v for k, v in values.items() if existing.get(k) != v}
            if changes:
                operations.append({"table": table, "action": "update", "id": row_id, "values": changes})
        return row_id

    def warning(reason: str, index: int | None = None) -> None:
        plan["review"].append({"reason": reason, "offer_index": index, "blocking": False})
        plan["evidence_summary"]["complete"] = False

    try:
        business_id = _id(source.get("business_id"))
        url = normalize_url(source.get("url"))
        parsed = urlparse(url)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise _Review("invalid_source_url")
        source_key = normalize_source_url(source.get("url"))
        if normalize_source_url(evidence.get("url")) != source_key:
            raise _Review("evidence_source_mismatch")
        for key in ("promotions", "offers", "items", "services"):
            if not isinstance(graph.get(key), list) or any(not isinstance(r, dict) for r in graph[key]):
                raise _Review(f"invalid_graph:{key}")
        promotions, offers, items, services = (graph[k] for k in ("promotions", "offers", "items", "services"))
        for rows, pk in ((promotions, "promotion_id"), (offers, "id"), (items, "offer_item_id"), (services, "service_id")):
            ids = [_id(r.get(pk)) for r in rows]
            if len(ids) != len(set(ids)):
                raise _Review("duplicate_graph_id")
        promotion_ids = {p["promotion_id"] for p in promotions}
        offer_ids = {o["id"] for o in offers}
        if any(p.get("business_id") != business_id or normalize_source_url(p.get("source_url")) != source_key for p in promotions):
            raise _Review("source_business_mismatch")
        if any(o.get("business_id") != business_id or o.get("promotion_id") not in promotion_ids or o.get("membership_plan_id") is not None for o in offers):
            raise _Review("invalid_offer_relationship")
        if any(i.get("offer_id") not in offer_ids for i in items) or any(s.get("business_id") != business_id for s in services):
            raise _Review("invalid_item_or_service_relationship")
        source_promotion_id = source.get("promotion_id")
        if source_promotion_id is not None and _id(source_promotion_id) not in promotion_ids:
            raise _Review("source_promotion_not_found")
        markdown = str(evidence.get("markdown") or "")
        observed_date = _date(evidence.get("observed_date"))
        coverage = evidence.get("breakpoint_coverage")
        if coverage is not None and (set(coverage) != BREAKPOINT_NAMES
                or not all(row.get("complete") is True for row in coverage.values())):
            warning("breakpoint_coverage_incomplete")
        for review in evidence.get("semantic_reviews") or []:
            if review.get("reason") not in BENIGN_REASONS:
                warning(review.get("reason", "purchase_semantics_requires_review"))
        raw_offers = evidence.get("offers")
        if not isinstance(raw_offers, list):
            raise _Review("invalid_evidence_offers")
        _check_variant_reconciliation(evidence, raw_offers, warning)
        empty_quote = str(evidence.get("no_current_offers_quote") or "").strip()
        explicitly_empty = (not raw_offers and evidence.get("explicitly_empty") is True
                            and plan["evidence_summary"]["complete"] and bool(empty_quote)
                            and _text(empty_quote) in _text(markdown)
                            and bool(re.search(r"\bno\b.{0,50}\b(?:specials?|promotions?|offers?)\b|\b(?:specials?|promotions?|offers?)\b.{0,50}\bnot\s+(?:currently\s+)?available\b", empty_quote, re.I)))
        page_campaign = _campaign({}, evidence)
        page_expired_matches = []
        if not raw_offers and observed_date and page_campaign["campaign_end_date"] and page_campaign["campaign_end_date"] < observed_date:
            # 页面只剩已过期的活动：同一结束日期（和标题）的现有促销全部下架
            page_expired_matches = [p["promotion_id"] for p in promotions if p.get("is_active") is True
                                    and p.get("campaign_end_date") == page_campaign["campaign_end_date"]
                                    and (not page_campaign["promotion_title"] or _text(p.get("promotion_title")) == _text(page_campaign["promotion_title"]))]

        active_offers = [o for o in offers if o.get("is_active") is True]

        def without_offers_verified(expired_quotes=frozenset()) -> bool:
            return page_without_offers(evidence, markdown, active_offers, page_expired_matches, expired_quotes)
        page_without_offers_verified = without_offers_verified()
        page_empty_verified = not raw_offers and page_without_offers_verified
        nothing_live = (not any(p.get("is_active") is True for p in promotions)
                        and not any(o.get("is_active") is True for o in offers))
        # An accessible page without offers cannot change a source that has nothing live: no-op, not review.
        if not raw_offers and plan["evidence_summary"]["accessible"] and markdown.strip() and nothing_live:
            plan["notes"].append({"reason": "no_offers_and_no_live_rows", "blocking": False})
            return plan
        if not plan["evidence_summary"]["accessible"] or (not markdown.strip() and not page_empty_verified) or (not raw_offers and not explicitly_empty and not page_empty_verified):
            if (not raw_offers and not page_empty_verified and plan["evidence_summary"]["accessible"]
                    and evidence.get("semantic_reviews")):
                # 购买语义复核滤掉了全部 offer：单独命名，不与空页面混淆
                raise _Review("all_offers_failed_purchase_semantics")
            raise _Review("inaccessible_empty_or_unresolved_evidence")
        if evidence.get("image_policy", {}).get("hold_parent_fields"):
            warning("image_candidates_shadow_or_unresolved")
        existing_items = {o["id"]: [i for i in items if i["offer_id"] == o["id"]] for o in offers}
        expired_campaigns = list(page_expired_matches)
        expected, non_promo, expired_quotes = collect_expected_offers(
            raw_offers, evidence, markdown, observed_date, promotions, services, business_id,
            plan, warning, expired_campaigns, rejected_keys)
        # A page whose only extracted lines are regular prices or expired campaigns carries no promotion: an empty page.
        if raw_offers and not expected and non_promo == len(raw_offers):
            if nothing_live:
                plan["notes"].append({"reason": "no_offers_and_no_live_rows", "blocking": False})
                return plan
            page_empty_verified = without_offers_verified(expired_quotes)
        expired_page_verified = bool(expired_campaigns and plan["evidence_summary"]["complete"] and not plan["review"])
        if not expected and not explicitly_empty and not page_empty_verified and not expired_page_verified:
            raise _Review(plan["review"][-1]["reason"] if plan["review"] else "no_validated_offers")
        complete = (plan["evidence_summary"]["complete"] and not plan["review"]
                    and (explicitly_empty or page_empty_verified or expired_page_verified or bool(expected)))
        if not complete:
            plan["evidence_summary"]["complete"] = False
        selected_promotions: dict[tuple, int] = {}
        promotion_quotes: dict[tuple, list[str]] = {}
        successful_campaigns: set[tuple] = set()
        for master, _, campaign, _, _ in expected:
            promotion_quotes.setdefault(_campaign_key(campaign), []).append(master["offer_raw_text"])
        matched: set[int] = set()
        expected_identities: set[tuple] = set()
        for master, desired_items, campaign, terms, offer_index in expected:
            campaign_key = _campaign_key(campaign)
            expected_identity = (campaign_key, _identity(master, desired_items),
                                 _raw_identity(master["offer_raw_text"]))
            if expected_identity in expected_identities:
                # 页面上同一条 offer 出现两次：只写一次
                continue
            expected_identities.add(expected_identity)
            if campaign_key not in selected_promotions:
                existing_promotion = select_existing_promotion(promotions, campaign, source_promotion_id)
                if existing_promotion is not None and existing_promotion["promotion_id"] in selected_promotions.values():
                    # 一个来源只有一行促销：同页的另一组活动字段并入同一行
                    selected_promotions[campaign_key] = existing_promotion["promotion_id"]
            if campaign_key not in selected_promotions:
                promo_values = promotion_values(
                    existing_promotion, campaign, business_id=business_id, url=url,
                    quotes=promotion_quotes[campaign_key], complete=complete,
                    hold_parent=bool(evidence.get("image_policy", {}).get("hold_parent_fields")),
                    database_rejected=promotion_rejected, notes=plan["notes"])
                selected_promotions[campaign_key] = emit(PROMOTIONS, promo_values, existing_promotion)
            promotion_id = selected_promotions[campaign_key]
            candidates = [o for o in offers if o["promotion_id"] == promotion_id
                          and _offer_match_key(o, existing_items[o["id"]]) == _offer_match_key(master, desired_items)]
            if len(candidates) > 1:
                # Several bundles of one service can coexist; a unique fixed
                # count/threshold preserves its ID without using the changed price.
                quantities = sorted((str(i.get("service_id") or _service_name_key(i.get("item_name"))),
                                     i.get("delivered_units")) for i in desired_items)
                narrower = [o for o in candidates if sorted(
                    (str(i.get("service_id") or _service_name_key(i.get("item_name"))), i.get("delivered_units"))
                    for i in existing_items[o["id"]]) == quantities
                    and _term_values(o)["min_quantity"] == terms["min_quantity"]]
                if len(narrower) == 1:
                    candidates = narrower
            if not candidates and not is_blanket_offer_text(master["offer_raw_text"]):
                candidates = [o for o in offers if o["promotion_id"] == promotion_id
                              and _nullable_item_match(o, _catalog_items(existing_items[o["id"]], services), master, desired_items)]
            if len(candidates) > 1 and raw_offers[offer_index].get("purchase_variant"):
                exact = [o for o in candidates if _raw_identity(o.get("offer_raw_text")) == _raw_identity(master["offer_raw_text"])]
                if len(exact) == 1:
                    candidates = exact
            if len(candidates) > 1:
                duplicates = identical_offers(candidates, existing_items)
                if not duplicates:
                    warning("ambiguous_offer_match", offer_index)
                    continue
                # 内容完全相同的重复 Offer：保留最小 ID，其余停用
                candidates = duplicates[:1]
                for extra in duplicates[1:]:
                    matched.add(extra["id"])
                    if extra.get("is_active") is True:
                        emit(OFFERS, {"is_active": False}, extra)
            # 唯一对应的失效记录随当前页面重新激活（master_values 带 is_active=True）
            existing_offer = candidates[0] if candidates else None
            if existing_offer and existing_offer["id"] in matched:
                warning("ambiguous_offer_match", offer_index)
                continue
            successful_campaigns.add(campaign_key)
            master_values = {**master, "business_id": business_id, "promotion_id": promotion_id, "membership_plan_id": None}
            if existing_offer is not None:
                tier = new_customer_tier_merge_patch(existing_offer, master)
                if tier:
                    master_values = {**existing_offer, **master_values, **tier}
            old_items = existing_items.get(existing_offer["id"], []) if existing_offer else []
            blanket = is_blanket_offer_text(master["offer_raw_text"])
            final_items = [match_existing_item(old_items, desired, blanket, services)
                           for desired in desired_items]
            resolved_items = [desired for desired, _ in final_items]
            if not blanket and any(item["service_id"] is None for item in resolved_items):
                plan["notes"].append({"reason": "service_mapping_pending", "offer_index": offer_index,
                                      "blocking": False})
            if not _activatable({"master": master_values, "items": resolved_items}):
                master_values["is_active"] = False
            if master_values["price_model"] == "per_unit" and master_values.get("discount_price") is None:
                plan["notes"].append({"reason": "per_unit_price_missing", "offer_index": offer_index,
                                      "blocking": False})
            offer_id = emit(OFFERS, master_values, existing_offer)
            if existing_offer:
                matched.add(offer_id)
            for desired, existing_item in final_items:
                emit(ITEMS, {**desired, "offer_id": offer_id}, existing_item)
            current_term = next((t for t in graph.get("terms", []) if t.get("offer_id") == offer_id), None)
            term_payload = {**terms, "offer_id": offer_id}
            has_terms = bool(terms["raw_terms"] or terms["min_quantity"] is not None
                             or terms["is_one_per_patient"] or terms["is_new_customer_required"]
                             or terms["is_membership_required"])
            if current_term is not None or has_terms:
                emit(TERMS, term_payload, current_term)
        successful_promotion_ids = {selected_promotions[key] for key in successful_campaigns}
        operations[:] = [op for op in operations if op["table"] != PROMOTIONS
                         or op["id"] in successful_promotion_ids]
        if plan["review"]:
            complete = False
            plan["evidence_summary"]["complete"] = False
        if complete:
            for offer in offers:
                if offer.get("is_active") is True and offer["id"] not in matched and (expected or not expired_page_verified or offer["promotion_id"] in expired_campaigns):
                    emit(OFFERS, {"is_active": False}, offer)
            for promotion in promotions:
                if promotion.get("is_active") is True and promotion["promotion_id"] not in selected_promotions.values() and (expected or not expired_page_verified or promotion["promotion_id"] in expired_campaigns):
                    emit(PROMOTIONS, {"is_active": False}, promotion)
        elif page_empty_verified or explicitly_empty:
            for offer in offers:
                if offer.get("is_active") is True:
                    emit(OFFERS, {"is_active": False}, offer)
            for promotion in promotions:
                if promotion.get("is_active") is True:
                    emit(PROMOTIONS, {"is_active": False}, promotion)
        check_protected_rows(operations, protections, offers, items, existing_items)
        if plan["review"] and not operations:
            plan["status"] = "review"
    except (_Review, WriterError) as exc:
        plan["status"] = "review"
        plan["operations"] = []
        plan["review"].append({"reason": str(exc), "blocking": True})
    return plan
