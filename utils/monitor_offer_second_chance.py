from __future__ import annotations

import json
from pathlib import Path

from utils.monitor_image_evidence import _norm, offer_identity
from utils.monitor_price_plan_offer import offer_rejection
from utils.monitor_price_store import atomic_json

# 拒绝原因的英文说明：告诉模型重新抽取时该怎么改
REASON_EXPLANATIONS = {
    "offer_raw_text_not_supported": (
        "offer_raw_text is not one continuous passage of the page. Quote exactly one contiguous passage "
        "verbatim; never join separate lines or fragments."),
    "per_unit_price_without_stated_rate": (
        "price_model=per_unit was used but the page states no price per unit. Use per_unit only when the page "
        "writes a per-unit rate ($X/unit, per unit, each); otherwise use total."),
    "unsupported_price_evidence": (
        "regular_price, discount_price, discount_amount or an item unit_price is not a number written in "
        "offer_raw_text. Use only numbers the page states; never add prices together or derive them from a discount."),
    "invalid_conditions_evidence": (
        "A condition's evidence is not quoted verbatim from the page. Quote the condition evidence exactly "
        "as written, or drop the condition."),
    "ambiguous_unit_price_context": (
        "The offer price sits next to a per-unit rate that belongs to another context. Quote only the passage "
        "whose price applies to this offer, or use the total price the page states."),
    "duplicate_offer_service": (
        "Two items of this offer resolve to the same service. Give each distinct service its own item_name "
        "taken from the page, and list each service once."),
    "price_or_discount_words": (
        "An item_name contains price or discount words. item_name is only the treatment or product name as the page "
        "writes it; prices, percentages and discount wording stay in offer_raw_text and the price fields."),
    "unclosed_parenthesis": (
        "offer_raw_text opens a parenthesis it does not close. Quote the passage so every parenthesis it opens is "
        "closed, as on the page."),
    "unsupported_scope_or_quantity": (
        "The scope, quantity or new-customer restriction is not supported by the page. Fill quantity, "
        "service_area and is_new_customer_required only as the page states them."),
}


def _explanation(reason: str) -> str:
    return REASON_EXPLANATIONS.get(
        reason, "The validator rejected this offer. Re-quote the page text verbatim and fill only facts the page states.")


def _names(offer: dict) -> set[str]:
    return {str(i.get("item_name") or "").strip().casefold() for i in offer.get("items", []) if isinstance(i, dict)}


def _same_fact(first: dict, second: dict) -> bool:
    """项目、新客与会员要求、条件、折扣数字与活动起止日期都相同。前几项是数据库 offer_fingerprint 的口径；
    日期不同的是另一期活动（同页的过期活动与当前活动），不能互相顶替。"""
    return offer_identity(first) == offer_identity(second) and all(
        _norm(first.get(field)) == _norm(second.get(field))
        for field in ("discount_price", "discount_amount", "discount_percent",
                      "campaign_start_date", "campaign_end_date"))


def second_chance(client, schema: dict, system_prompt: str, source_text: str, markdown: str,
                  offers: list[dict], directory: Path) -> tuple[list[dict], dict]:
    if not source_text.strip():
        # 没有可见文本（遮罩清空等）时无从重新引用，也不把模型自己的输出回送给模型
        return offers, {"rejected": 0, "recovered": 0}
    reasons = {index: offer_rejection(offer, markdown) for index, offer in enumerate(offers)}
    rejected = {index: reason for index, reason in reasons.items() if reason}
    if not rejected:
        return offers, {"rejected": 0, "recovered": 0}
    request = {"content": source_text,
               "rejected_offers": [{"offer": offers[index], "rejection_reason": reason,
                                    "reason_explanation": _explanation(reason)}
                                   for index, reason in rejected.items()],
               "instruction": (
                   "Each rejected offer failed validation. For each one, re-extract it from the page content: quote one "
                   "contiguous passage verbatim as offer_raw_text and fill only numbers the page states. "
                   "Omit an offer you cannot make satisfy the explanation. Return only the corrected offers; "
                   "all_offers_extracted, no_current_offers_quote and campaign dates keep the page's own values.")}
    response = client.create_json_response([
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": json.dumps(request, ensure_ascii=False)}], json_schema=schema)
    accepted = [o for o in response.get("offers", []) if isinstance(o, dict) and offer_rejection(o, markdown) is None]
    # 模型常把已通过的 offer 一并返回：与已保留 offer 是同一事实（与数据库 offer_fingerprint 同口径）的不再加入，
    # 否则同一 promotion 出现两条相同指纹的 active offer，整个待执行 SQL 被唯一索引回滚。
    # 其余返回 offer 替换同一事实或项目名称相同的被拒 offer；没有被替换的被拒 offer 保留原样，让计划照常报出原因。
    valid = [o for index, o in enumerate(offers) if index not in rejected]
    replaced, added = set(), []
    for candidate in accepted:
        if any(_same_fact(candidate, kept) for kept in valid + added):
            continue
        targets = [index for index in rejected if index not in replaced
                   and (_same_fact(candidate, offers[index]) or _names(candidate) & _names(offers[index]))]
        replaced.update(targets[:1])
        added.append(candidate)
    result = [o for index, o in enumerate(offers) if index not in replaced] + added
    stats = {"rejected": len(rejected), "recovered": len(added)}
    atomic_json(directory / "extraction_second_chance.json",
                {"rejected": [{"index": index, "reason": reason} for index, reason in rejected.items()],
                 "response": response, "result": result, "stats": stats})
    return result, stats
