from __future__ import annotations

import json
from pathlib import Path

from utils.db_rejection import is_extraction_guard
from utils.monitor_image_evidence import _norm, offer_identity
from utils.monitor_offer_reextract import CORRECTION_KEY, correction_identity
from utils.monitor_price_plan_common import _Review
from utils.monitor_price_plan_offer import _resolve_items, _validated_offer, offer_rejection
from utils.monitor_price_store import atomic_json
from utils.offer_fingerprint import normalize_offer_raw_text
from utils.offer_purchase_semantics import normalize_purchase_offers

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
        "The offer price sits next to a per-unit rate that belongs to another context. Quote only the contiguous "
        "passage whose price applies to this offer (for a package total, omit the nearby per-unit rate; for a "
        "per-unit offer, omit the nearby package total). Do not join both prices into one offer_raw_text."),
    "duplicate_offer_service": (
        "Two items of this offer resolve to the same service. Keep exactly one promo_offer_items row per service. "
        "For a buy-X-get-Y of the same service, put the paid and complimentary quantities on that single item "
        "(both counts on the same row, or quantity null when there is no single delivered count) and leave the "
        "complimentary wording in offer_raw_text; do not split a paid row and a complimentary row."),
    "empty": (
        "An item_name holds only a price or discount (for example '$350' or '20% off'). item_name is the treatment "
        "or product name as the page writes it; prices, percentages and discount wording stay in offer_raw_text "
        "and the price fields."),
    "unsupported_scope_or_quantity": (
        "The scope, quantity or new-customer restriction is not supported by the page. Fill quantity, "
        "service_area and is_new_customer_required only as the page states them."),
}


def _explanation(reason: str, error_text: str | None = None) -> str:
    base = REASON_EXPLANATIONS.get(
        reason, "The validator rejected this offer. Re-quote the page text verbatim and fill only facts the page states.")
    if not error_text:
        return base
    return (
        base + " A previous planned write of this offer was rejected by the database or a write gate. "
        "Re-extract the offer so that error cannot recur. The database or gate error was:\n" + error_text
    )


def _offer_key(offer: dict) -> str:
    return normalize_offer_raw_text(str(offer.get("offer_raw_text") or ""))


def _stored_keys(offer: dict, markdown: str) -> set[str]:
    """抽取原文的键，加上计划会写入的原文键：与 offer_rejection 相同，先做购买语义拆分，再经 _validated_offer
    清理与收窄原文。数据库拒绝记录的 offer_key 取自写入的原文（monitor_sql_rejections.offer_reference）。"""
    keys = {_offer_key(offer)}
    pieces, _ = normalize_purchase_offers([offer], markdown)
    for piece in pieces:
        try:
            master, _ = _validated_offer(piece, markdown, _resolve_items(piece, [], None))
        except _Review:
            continue
        if master is not None:
            keys.add(normalize_offer_raw_text(master["offer_raw_text"]))
    return {key for key in keys if key}


def _prior_by_key(prior_errors: list[dict]) -> dict[str, list[dict]]:
    matched: dict[str, list[dict]] = {}
    for entry in prior_errors:
        if not entry.get("error") or not is_extraction_guard(entry.get("guard")):
            continue
        key = entry.get("offer_key")
        if key:
            matched.setdefault(key, []).append(entry)
    return matched


def _match_prior(priors: dict[str, list[dict]], offer: dict, markdown: str) -> list[dict]:
    """与这条抽取 offer 原文键或写入键相同的拒绝记录（可能是连锁各分店各一条）。命中不止一个不同的键时不猜，返回空。"""
    keys = [key for key in _stored_keys(offer, markdown) if key in priors]
    return list(priors[keys[0]]) if len(keys) == 1 else []


def _correction_schema(schema: dict) -> dict:
    """回答格式：每条改正带上它替换的被拒 offer 的编号；offer 结构与文本抽取相同。"""
    offer = schema.get("properties", {}).get("offers", {}).get("items", {"type": "object"})
    return {"type": "object", "required": ["corrections"], "additionalProperties": False,
            "properties": {"corrections": {"type": "array", "items": {
                "type": "object", "required": ["rejected_index", "offer"], "additionalProperties": False,
                "properties": {"rejected_index": {"type": "integer"}, "offer": offer}}}}}


def _same_fact(first: dict, second: dict) -> bool:
    """项目、新客与会员要求、条件、折扣数字与活动起止日期都相同。前几项是数据库 offer_fingerprint 的口径；
    日期不同的是另一期活动（同页的过期活动与当前活动），不能互相顶替。"""
    return offer_identity(first) == offer_identity(second) and all(
        _norm(first.get(field)) == _norm(second.get(field))
        for field in ("discount_price", "discount_amount", "discount_percent",
                      "campaign_start_date", "campaign_end_date", "date_evidence", "location_evidence"))


def second_chance(client, schema: dict, system_prompt: str, source_text: str, markdown: str,
                  offers: list[dict], directory: Path, prior_errors: list[dict] | None = None) -> tuple[list[dict], dict]:
    if not source_text.strip():
        # 没有可见文本（遮罩清空等）时无从重新引用，也不把模型自己的输出回送给模型
        return offers, {"rejected": 0, "recovered": 0, "prior_errors_used": []}
    prior_errors = list(prior_errors or [])
    priors = _prior_by_key(prior_errors)
    reasons, errors, matched_priors = {}, {}, {}
    for index, offer in enumerate(offers):
        reason = offer_rejection(offer, markdown)
        entries = _match_prior(priors, offer, markdown) if priors else []
        prior = entries[0] if entries else None
        if entries:
            matched_priors[index] = entries
        if reason or prior:
            reasons[index] = reason or (prior.get("guard") or "database_rejected")
            if prior and prior.get("error"):
                errors[index] = prior["error"]
    rejected = reasons
    if not rejected:
        return offers, {"rejected": 0, "recovered": 0, "prior_errors_used": []}
    request = {"content": source_text,
               "rejected_offers": [
                   {**{"index": index, "offer": offers[index], "rejection_reason": reason,
                       "reason_explanation": _explanation(reason, errors.get(index))},
                    **({"database_error": errors[index]} if index in errors else {})}
                   for index, reason in rejected.items()],
               "instruction": (
                   "Each rejected offer failed validation or a previous database/gate write. For each one, re-extract it "
                   "from the page content: quote one contiguous passage verbatim as offer_raw_text and fill only numbers "
                   "the page states. The same service may appear only once in items[]. If database_error is present, "
                   "change the offer structure or wording so that error cannot recur. Return one correction per fixed "
                   "offer with rejected_index set to that offer's index; omit an offer you cannot make satisfy the "
                   "explanation. Do not return offers that were not rejected.")}
    response = client.create_json_response([
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": json.dumps(request, ensure_ascii=False)}], json_schema=_correction_schema(schema))
    # 改正按编号替换原来的被拒 offer（改了 item_name 也能对上）。改正要通过同一套校验，且不能与已保留的 offer 是
    # 同一事实（与数据库 offer_fingerprint 同口径），否则同一 promotion 出现两条相同指纹的 active offer，整个待执行 SQL
    # 被唯一索引回滚。没有被替换的被拒 offer 保留原样，让计划照常报出原因；编号以外的返回内容不采用。
    result = list(offers)
    replaced = set()
    for correction in response.get("corrections", []):
        index, candidate = correction.get("rejected_index"), correction.get("offer")
        if (index not in rejected or index in replaced or not isinstance(candidate, dict)
                or offer_rejection(candidate, markdown) is not None):
            continue
        if any(_same_fact(candidate, kept) for position, kept in enumerate(result) if position != index
               and (position not in rejected or position in replaced)):
            continue
        if index in matched_priors:
            # 改正它所替换的拒绝记录身份写回改正本身：计划只让这一条改正越过这些记录，原件与其他同键 offer 照常排除
            candidate = {**candidate, CORRECTION_KEY: {
                "identities": [correction_identity(entry) for entry in matched_priors[index]]}}
        result[index] = candidate
        replaced.add(index)
    used, identities = [], []
    seen, seen_identities = set(), []
    for index in rejected:
        for prior in matched_priors.get(index, []):
            token = prior.get("offer_key") or prior.get("offer_id")
            if token is not None and token not in seen:
                used.append(token)
                seen.add(token)
            identity = correction_identity(prior)
            if identity not in seen_identities:
                identities.append(identity)
                seen_identities.append(identity)
    stats = {"rejected": len(rejected), "recovered": len(replaced), "prior_errors_used": used}
    if identities:
        stats["prior_identities_used"] = identities
        stats["accepted_corrections"] = [
            {"index": index, "identities": result[index][CORRECTION_KEY]["identities"]}
            for index in sorted(replaced) if CORRECTION_KEY in result[index]]
    atomic_json(directory / "extraction_second_chance.json",
                {"rejected": [{"index": index, "reason": reason} for index, reason in rejected.items()],
                 "response": response, "result": result, "stats": stats})
    return result, stats
