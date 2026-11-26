from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any, Callable, Mapping

from utils.clinic_service_extraction import is_promo_offer
from utils.db_write_repair import repaired_item_name, repaired_offer_text
from utils.db_write_rules import offer_text_problem, stored_item_name_problem
from utils.decision_questions import (
    MEMBER_BENEFITS, answers, new_customer_question, offer_kind, requires_new_customer, terms_paragraphs)
from utils.extraction_persist_pricing import build_master_from_offer, route_offer
from utils.llm_http_clients import ExtractionPayloadInvalid
from utils.llm_quota_fallback import ANSWER_CACHE_VERSION, answering_model
from utils.offer_conditions import card_condition_questions, card_conditions, section_context
from utils.offer_evidence_validator import validate_offer_evidence
from utils.offer_purchase_semantics import normalize_purchase_offers
from utils.offer_price_normalize import discount_only_price_model
from utils.offer_scope_filter import (
    clean_item_name, exclude_reason, item_name_problems, multiple_services_reason, non_promotable_reason,
    prefetch_offer_decisions, short_item_label)
from utils.offer_stage_spec import MASTER_COLUMNS, MEMBERSHIPS, PROMOTIONS, SOURCE_SPEC, SYSTEM_PROMPT, TASK_PROMPTS
from utils.promo_offer_items_db import is_blanket_offer_text
from utils.render_review import claim_anchors


def build_messages(table: str, row: dict[str, Any], evidence: str) -> list[dict[str, str]]:
    header = f"Source URL: {row['source_url']}\n"
    if table == MEMBERSHIPS:
        header += (f"Membership plan: {row['membership_name']} (fee {row['membership_price']}, "
                   f"{row['billing_period']})\n")
    return [{"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": f"{TASK_PROMPTS[table]}\n{header}\nCONTENT:\n{evidence}"}]


def extract_source(client: Any, schema: dict[str, Any], table: str, row: dict[str, Any], evidence: str,
                   cache_dir: Path) -> dict[str, Any]:
    """LLM 结果按 (表, 发给 LLM 的消息、schema、模型的哈希) 缓存，不含来源 id：
    连锁分店内容相同的促销共用同一份回答，同一次运行中各分店的 offer 一致。"""
    messages = build_messages(table, row, evidence)

    def path_for(model: str) -> Path:
        digest = hashlib.sha256("\n\x00".join([table, json.dumps(messages, ensure_ascii=False),
                                               json.dumps(schema, sort_keys=True), model,
                                               ANSWER_CACHE_VERSION]).encode()).hexdigest()
        return cache_dir / f"{table}_{digest[:24]}.json"
    path = path_for(str(client.model))
    if path.exists():
        return json.loads(path.read_text())
    payload = client.create_json_response(messages, json_schema=schema)
    if (not isinstance(payload, dict) or not isinstance(payload.get("offers"), list)
            or not all(isinstance(offer, dict) for offer in payload["offers"])):
        raise ExtractionPayloadInvalid(f"llm_payload_invalid:{table}:{row[SOURCE_SPEC[table]['id']]}")
    cache_dir.mkdir(parents=True, exist_ok=True)
    # 存在实际回答的模型名下：主模型额度用尽时由备用模型回答，额度恢复后主模型重新抽取
    path_for(answering_model(client)).write_text(json.dumps(payload, ensure_ascii=False, indent=2))
    return payload


def _skip_reason(offer: dict[str, Any], card: str | None) -> str:
    """route_offer 判定不是促销时给出原因：决策模型判为只有赠送、credit 或积分（没有价格）时归入 gift_only。"""
    reason = exclude_reason(offer, card)
    if reason:
        return reason
    if not is_promo_offer(offer):
        return "gift_only" if offer_kind(offer.get("offer_raw_text"), card) == "gift_only" else "no_price_fact"
    return "not_promo"


def _finalize(validated: dict[str, Any], master: dict[str, Any], items: list[dict[str, Any]]) -> tuple[dict, list] | str:
    """通过返回 (master, items)，否则返回拒绝原因。"""
    blanket = is_blanket_offer_text(str(master["offer_raw_text"]))
    master["is_package"] = not blanket and (validated.get("is_package") is True
                                            or validated.get("purchase_type") == "bundle")
    # 名称、数量、单价完全相同的 item 是同一项（LLM 把「8 或 10 次」写成两条相同的 item）
    unique: dict[tuple, dict[str, Any]] = {}
    for item in items:
        unique.setdefault((" ".join(str(item.get("item_name") or "").split()).casefold(), item.get("quantity"),
                           item.get("unit_price")), item)
    items = list(unique.values())
    if len(items) > 1 and not master["is_package"]:
        return "unresolved_purchase_composition"
    if master["is_package"]:
        items = [dict(item, unit_price=None) for item in items]
    master["price_model"] = discount_only_price_model(master)
    # 套餐 items 的 unit_price 为 NULL，数据库激活守卫要求单价 offer 每个 item 的 unit_price 等于成交单价，套餐单价 offer 永远无法激活
    if master["is_package"] and master["price_model"] == "per_unit":
        return "per_unit_package"
    if not master["is_package"] and master["price_model"] == "per_unit":
        price = master.get("discount_price")
        if price is None or price <= 0:
            return "per_unit_price_incomplete"
        if any(item.get("unit_price") is None or abs(float(item["unit_price"]) - price) > 0.011 for item in items):
            return "per_unit_item_price_incomplete"
    if not master["is_package"] and master["price_model"] != "per_unit":
        # 与数据库触发器 normalize_promo_offer_item_unit_price 相同：单项 offer 的 unit_price = 成交价 / 交付数量；
        # 计划与写入后的数据一致，重复运行不会产生「改回原值」的更新
        price = master.get("discount_price")
        items = [dict(item, unit_price=None if price is None else round(float(price) / float(item.get("quantity") or 1), 4))
                 for item in items]
    return master, items


def candidates_from_payload(payload: dict[str, Any], table: str, row: dict[str, Any],
                            evidence: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """LLM offers 经拆分、证据校验、gift-only 过滤、blanket 处理后得到候选 offer。"""
    spec = SOURCE_SPEC[table]
    plan_id = row[spec["id"]] if table == MEMBERSHIPS else None
    candidates: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    seen: set[str] = set()

    def reject(text: Any, reason: str) -> None:
        rejected.append({"offer_raw_text": str(text or "")[:300], "reason": reason})

    cards = [card for card in row[spec["content"]] or [] if isinstance(card, str)]

    def decision_card(card: str | None) -> str | None:
        # 问决策模型时会员权益行标明来源：权益列表里的价格是会员价，不是常规价格
        if table != MEMBERSHIPS:
            return card
        return f"{MEMBER_BENEFITS}: {card}" if card else MEMBER_BENEFITS

    def card_of(text: Any) -> str | None:
        # offer 原文所在的那张卡片（含追加的条款段落）；不唯一时不作为条件证据
        key = " ".join(str(text or "").split()).casefold()
        found = [card for card in cards if key and key in " ".join(card.split()).casefold()]
        return found[0] if len(found) == 1 else None

    def trimmed_raw_text(text: Any) -> Any:
        # LLM 给出的原文跨越卡片中连续几行时，只保留到最后一行带金额或百分比的行（之后的说明行属于条件，不属于 offer 原文）
        if not isinstance(text, str):
            return text
        key = " ".join(text.split()).casefold()
        for card in cards:
            lines = [" ".join(line.split()) for line in card.splitlines() if line.strip()]
            for start in range(len(lines)):
                for end in range(start + 1, len(lines)):
                    if " ".join(lines[start:end + 1]).casefold() == key:
                        priced = [i for i in range(start, end + 1) if claim_anchors(lines[i])]
                        if priced and priced[-1] < end:
                            return " ".join(lines[start:priced[-1] + 1])
        return text

    def headline_for_terms(offer: dict[str, Any], is_terms: bool) -> dict[str, Any]:
        # LLM 从卡片后的条款段落取了原文时（决策第 4 条：条款只是条件证据），改用同一张卡片中
        # 条款之前、带有同一折扣数值的唯一标题行作为原文；item 名称由原文的短标签确定
        text = offer.get("offer_raw_text")
        if not isinstance(text, str) or not is_terms:
            return offer
        anchors = set(claim_anchors(text))
        prefix = " ".join(text.split()[:6]).casefold()
        for card in cards:
            lines = [line.strip() for line in card.splitlines() if line.strip()]
            terms_at = next((i for i, line in enumerate(lines) if prefix and prefix in " ".join(line.split()).casefold()), None)
            if terms_at is None:
                continue
            headlines = [line for line in lines[:terms_at] if set(claim_anchors(line)) & anchors]
            if len(headlines) == 1:
                items = offer.get("items") or [{}]
                return {**offer, "offer_raw_text": headlines[0],
                        "items": [{**items[0], "item_name": None, "quantity": None, "unit_price": None}]}
        return offer

    # 第一轮：LLM 给出的原文是不是条款段落（一次请求问完全部原文）
    originals = list(payload["offers"])
    terms = terms_paragraphs([o.get("offer_raw_text") for o in originals])
    staged: list[tuple[dict[str, Any], str | None]] = []
    for original, is_terms in zip(originals, terms):
        original = headline_for_terms(original, is_terms)
        original = {**original, "offer_raw_text": trimmed_raw_text(original.get("offer_raw_text"))}
        offers, reviews = normalize_purchase_offers([original], evidence)
        for review in reviews:
            if review["reason"] != "generic_offer_scope":
                reject(review.get("offer_raw_text"), review["reason"])
        staged += [(offer, card_of(offer.get("offer_raw_text"))) for offer in offers]

    # 第二轮：拆分后的 offer 的种类、item 名称与卡片条件句一起问（之后逐条判断读缓存）
    prefetch_offer_decisions([(offer, decision_card(card)) for offer, card in staged])
    answers([question for offer, card in staged if card
             for question in card_condition_questions(card, str(offer.get("offer_raw_text") or ""))])

    validated_offers: list[tuple[dict[str, Any], str | None, list[str]]] = []
    for offer, card in staged:
        offer = {**offer, "offer_raw_text": repaired_offer_text(offer.get("offer_raw_text"))}
        decision = validate_offer_evidence(offer, evidence, member_context=table == MEMBERSHIPS, scope_text=card,
                                           section_text=section_context(offer["offer_raw_text"], evidence,
                                                                        row.get("promotion_title")))
        if not decision.accepted:
            reject(offer.get("offer_raw_text"), decision.reason)
            continue
        validated = dict(decision.offer)
        # 卡片中有条件句时条件取自卡片原文，LLM 挑选的条件只在卡片没有条件句时使用
        stated = card_conditions(card, str(validated.get("offer_raw_text") or "")) if card else []
        if stated:
            validated["conditions"] = stated
        validated_offers.append((validated, card, stated))
    answers([new_customer_question("\n".join([str(v.get("offer_raw_text") or ""), *stated]))
             for v, _, stated in validated_offers])

    for validated, card, stated in validated_offers:
        # 新客限制由原文确定：offer 原文或卡片条件句写明只限新客、首次购买时为 true
        if requires_new_customer("\n".join([str(validated.get("offer_raw_text") or ""), *stated])):
            validated["is_new_customer_required"] = True
        if table == MEMBERSHIPS:
            validated["is_membership_required"] = True
        unsuitable = non_promotable_reason(validated, decision_card(card))
        if unsuitable:
            reject(validated.get("offer_raw_text"), unsuitable)
            continue
        if route_offer(validated) != "promo":
            reject(validated.get("offer_raw_text"), _skip_reason(validated, decision_card(card)))
            continue
        master, items = build_master_from_offer(
            validated, business_id=row["business_id"], promotion_id=row[spec["id"]] if table == PROMOTIONS else 0,
            source_url=row["source_url"], membership_plan_id=plan_id)
        outcome = _finalize(validated, master, items)
        if isinstance(outcome, str):
            reject(master["offer_raw_text"], outcome)
            continue
        master, items = outcome
        problem = multiple_services_reason(master) or offer_text_problem(master["offer_raw_text"], master["price_model"])
        if problem:
            reject(master["offer_raw_text"], problem)
            continue
        hints = [i.get("service_name") for i in validated.get("items") or []]
        # LLM 给出的 item 名称必须是不超过 ITEM_NAME_MAX_LENGTH 的短语；
        # LLM 未给出 item 名称，或 blanket offer 的名称不合格时，名称取 offer 原文的短标签
        blanket = is_blanket_offer_text(master["offer_raw_text"])
        given = [clean_item_name(item.get("item_name")) for item in items]
        if not blanket:
            # 名称的结构问题（价格措辞、换行、首尾标点、括号不成对、过长）清洗后再判断
            given = [repaired_item_name(name) if stored_item_name_problem(name, "") else name for name in given]
        given_problems = item_name_problems(given) if blanket else [""] * len(given)
        names = [name if name and not problem else short_item_label(master["offer_raw_text"])
                 for name, problem in zip(given, given_problems)]
        plan_items = [{"item_name": names[index],
                       "delivered_units": item.get("quantity"),
                       "unit_price": item.get("unit_price"),
                       "service_name_hint": hints[index] if len(hints) == len(items) else None}
                      for index, item in enumerate(items)]
        if not blanket and any(item_name_problems([item["item_name"] for item in plan_items])):
            reject(master["offer_raw_text"], "item_name_invalid")
            continue
        master["promotion_id"] = row[spec["id"]] if table == PROMOTIONS else None
        master["membership_plan_id"] = plan_id
        fingerprint = _fingerprint(master)
        if fingerprint in seen:
            reject(master["offer_raw_text"], "duplicate_in_source")
            continue
        seen.add(fingerprint)
        candidates.append({"fingerprint": fingerprint, "master": _plain(master),
                           "blanket": blanket, "items": plan_items})
    return _merge_restated_offers(candidates, reject), rejected


_DEAL_FIELDS = ("price_model", "regular_price", "discount_price", "discount_percent", "discount_amount",
                "is_package", "is_new_customer_required", "is_membership_required")


def _merge_restated_offers(candidates: list[dict[str, Any]], reject: Callable[[Any, str], None]) -> list[dict[str, Any]]:
    """同一来源中 item、价格字段与客户限制都相同的 offer 是页面对同一优惠的重复表述，只保留条件最多的一条。"""
    def deal(candidate: Mapping[str, Any]) -> str:
        master = candidate["master"]
        items = sorted((" ".join(str(i["item_name"]).split()).casefold(), i["delivered_units"], i["unit_price"])
                       for i in candidate["items"])
        return json.dumps([[master.get(f) for f in _DEAL_FIELDS], items], default=str)

    kept: dict[str, dict[str, Any]] = {}
    for candidate in candidates:
        key = deal(candidate)
        other = kept.get(key)
        if other is None:
            kept[key] = candidate
            continue
        more, less = sorted((other, candidate), key=lambda c: len(c["master"].get("conditions") or []), reverse=True)
        kept[key] = more
        reject(less["master"]["offer_raw_text"], "duplicate_in_source")
    return list(kept.values())


def _fingerprint(master: dict[str, Any]) -> str:
    """计划内的 offer 身份：来源 + 规范化原文（保留非 ASCII 字符）；数据库 offer_fingerprint 由触发器另行计算。"""
    if master.get("membership_plan_id") is not None:
        source = f"m:{master['membership_plan_id']}"
    else:
        source = f"p:{master['promotion_id']}"
    text = re.sub(r"[\W_]+", " ", str(master["offer_raw_text"]).casefold()).strip()
    return f"{source}|{text}"


def _plain(master: dict[str, Any]) -> dict[str, Any]:
    return {key: master.get(key) for key in MASTER_COLUMNS}
