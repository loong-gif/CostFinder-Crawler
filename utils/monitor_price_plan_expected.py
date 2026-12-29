from __future__ import annotations

import json

from utils.decision_questions import chosen
from utils.monitor_price_plan_campaign import _campaign, matching_active_campaigns
from utils.monitor_price_plan_common import _Review, _text
from utils.monitor_price_plan_offer import _resolve_items, _term_values, _validated_offer
from utils.monitor_price_plan_variant import _variant_catalog_complete, _variant_reconciliation_records
from utils.monitor_price_writer_plan import WriterError
from utils.offer_fingerprint import normalize_offer_raw_text
from utils.offer_stage_reconcile import units_not_delivered
from utils.offer_stage_spec import BENIGN_REASONS


def _check_location(quote: str, business: dict) -> None:
    branch = {key: business.get(key) for key in ("name", "address", "city", "state")}
    result, = chosen([{"type": "choice", "criteria": {
        "included": "This branch is explicitly eligible under the quoted terms.",
        "excluded": "The restriction excludes this branch or an exhaustive list omits it.",
        "uncertain": "The branch cannot be identified or eligibility is unclear."
    }, "instructions": "Does the location restriction allow this branch? A shared brand is insufficient. "
                       + json.dumps({"branch": branch, "restriction": quote}, ensure_ascii=False)}])
    if result != "included":
        raise _Review("offer_location_" + result)


def collect_expected_offers(raw_offers: list, evidence: dict, markdown: str, observed_date: str | None,
                            promotions: list[dict], services: list[dict], business_id: int,
                            plan: dict, warning, expired_campaigns: list,
                            rejected_keys: set[str],
                            index_keys: dict[int, set[str]] | None = None,
                            business: dict | None = None) -> tuple[list, int, set[str]]:
    """返回 (当前 offer, 不构成促销的条数, 已过期 offer 的原文)。rejected_keys 是数据库拒过的 offer 原文键；
    index_keys 为已采用改正的 offer 下标各自仍要排除的键（去掉了它改正的那条记录）。"""
    expected: list[tuple[dict, list[dict], dict, dict, int]] = []
    non_promo = 0
    expired_quotes: set[str] = set()
    title_only: list = []
    for index, raw in enumerate(raw_offers):
        if not isinstance(raw, dict):
            warning("invalid_offer_evidence", index)
            continue
        verified_image = raw.get("visibility") == "image_only" and (
            evidence.get("image_review_complete") is True or
            (evidence.get("image_policy", {}).get("version") == 1 and raw.get("dual_read_verified") is True))
        if raw.get("visibility") != "visible_match" and not verified_image:
            reason = "extracted_quote_not_in_verified_text" if evidence.get("prior_visual_receipt") else "unresolved_image_or_visibility"
            warning(reason, index)
            continue
        try:
            if location := raw.get("location_evidence"):
                if not location.strip() or " ".join(location.split()) not in " ".join(markdown.split()):
                    raise _Review("unsupported_location_evidence")
                if not business or business.get("business_id") != business_id:
                    raise _Review("offer_location_uncertain")
                _check_location(location, business)
            campaign = _campaign(raw, evidence)
            if observed_date and campaign["campaign_end_date"] and campaign["campaign_end_date"] < observed_date:
                # 已过期的活动不写入（先于价格与条件核验判定）；同一结束日期（和标题）的现有促销全部下架
                matches = matching_active_campaigns(promotions, campaign)
                if not matches and campaign["promotion_title"]:
                    # 现有促销没有结束日期时按相同的活动标题匹配；"Specials" 这类通用标题也可能是仍有效的促销，
                    # 只在整页没有任何当前 offer 时才停用（循环结束后判定）
                    title_only.extend(p["promotion_id"] for p in promotions if p.get("is_active") is True
                                      and p.get("campaign_end_date") is None
                                      and _text(p.get("promotion_title")) == _text(campaign["promotion_title"]))
                expired_campaigns.extend(p["promotion_id"] for p in matches)
                non_promo += 1
                expired_quotes.add(_text(raw.get("offer_raw_text")))
                plan["notes"].append({"reason": "expired_campaign_not_written", "offer_index": index,
                                      "promotion_ids": [p["promotion_id"] for p in matches], "blocking": False})
                continue
            resolved_items = _resolve_items(raw, services, business_id)
            master, reason = _validated_offer(raw, markdown, resolved_items, evidence.get("page_title"))
            if master is None and reason in BENIGN_REASONS:
                # 赠品、没有可存价格的条目不是可写的 offer：过滤，不存也不审查
                non_promo += 1
                plan["notes"].append({"reason": reason, "offer_index": index, "blocking": False})
                continue
            if master is None:
                warning(reason, index)
                continue
            # 批次门禁 G 在执行时回滚整个文件：写入前按同一规则只拒绝这条 offer
            if units_not_delivered(master, [{**item, "action": "insert"} for item in resolved_items]):
                warning("units_in_text_not_delivered", index)
                continue
            excluded = (index_keys or {}).get(index, rejected_keys)
            if normalize_offer_raw_text(master["offer_raw_text"]) in excluded:
                warning("database_rejected", index)
                continue
            if master["price_model"] == "from":
                if _variant_reconciliation_records(evidence) and not _variant_catalog_complete(evidence):
                    warning("starting_price_variant_set_incomplete", index)
                    continue
                plan["notes"].append({"reason": "starting_price_variant_set_incomplete",
                                      "offer_index": index, "blocking": False})
                plan["evidence_summary"]["complete"] = False
            for field in ("date_evidence", "location_evidence"):
                quote = raw.get(field)
                if quote and _text(quote) not in {_text(c) for c in master.get("conditions") or []}:
                    master["conditions"] = [*(master.get("conditions") or []), quote]
            terms = _term_values(master)
            expected.append((master, resolved_items, campaign, terms, index))
        except (_Review, WriterError) as exc:
            warning(str(exc), index)
    if title_only and not expected:
        matched = sorted(set(title_only) - set(expired_campaigns))
        expired_campaigns.extend(matched)
        plan["notes"].append({"reason": "expired_campaign_matched_by_title", "promotion_ids": matched, "blocking": False})
    return expected, non_promo, expired_quotes
