"""offer 能否作为服务 offer 存储：offer 是什么、item 名称是否合格由决策模型判断（utils/decision_questions.py），
括号配对、长度、标点等结构检查是确定性的。"""
from __future__ import annotations

import re
from typing import Any, Dict, List, Sequence

from utils.decision_questions import (
    ITEM_NAME, REGULAR_PRICE, TERMS_PARAGRAPH, answers, item_name_kinds, item_name_question, member_target_question,
    price_only, price_only_question,
    member_targets, offer_kind, offer_kind_question, regular_price_question, regular_prices, terms_paragraph_question,
    terms_paragraphs)

# 由 exclude_reason 排除、不进 promo_offer_master 的 offer 种类
EXCLUDED_KINDS = ("consultation", "membership_plan", "skincare_product")
# offers 阶段在价格校验之后拒绝的 offer 种类（non_promotable_reason）
UNPROMOTABLE_KINDS = ("membership_term_offer", "gift_card_offer", "non_service_target", "fragment_offer_text")
_CONSULTATION_NAMES = {"free consultation", "consultation"}


def _treatment_service(offer: Dict[str, Any]) -> bool:
    from utils.skincare_products import is_treatment_service

    return is_treatment_service(offer)


def exclude_reason(offer: Dict[str, Any], card: str | None = None) -> str:
    """consultation / membership_plan / skincare_product 之一，或空串。服务名与模板字段是确定的枚举值，先看字段；
    其余由决策模型判断 offer 原文是什么。挂在会员计划上的 offer 是会员价，不是计划费用；治疗类服务不是零售产品。"""
    service = str(offer.get("service_name") or "").strip()
    linked_plan = bool(offer.get("membership_plan_id"))
    if service.casefold() in _CONSULTATION_NAMES:
        return "consultation"
    if not linked_plan and (service == "Membership" or str(offer.get("template_type") or "").strip().lower() == "membership"):
        return "membership_plan"
    if service == "Skincare Product":
        return "skincare_product"
    kind = offer_kind(offer.get("offer_raw_text"), card)
    if kind == "membership_plan" and linked_plan:
        return ""
    if kind == "skincare_product" and _treatment_service(offer):
        return ""
    return kind if kind in EXCLUDED_KINDS else ""


def is_consultation_offer(offer: Dict[str, Any]) -> bool:
    return exclude_reason(offer) == "consultation"


def is_membership_plan_offer(offer: Dict[str, Any]) -> bool:
    """会员计划的费用本身，不是具体治疗的价格。"""
    return exclude_reason(offer) == "membership_plan"


def is_skincare_product_offer(offer: Dict[str, Any]) -> bool:
    return exclude_reason(offer) == "skincare_product"


def should_exclude_from_offer_master(offer: Dict[str, Any]) -> bool:
    return bool(exclude_reason(offer))


def prefetch_offer_decisions(entries: Sequence[tuple[Dict[str, Any], str | None]]) -> None:
    """一个页面的全部 offer（及所在卡片）的种类与 item 名称问题合成一次请求，之后逐条判断时读缓存。"""
    questions = [offer_kind_question(offer.get("offer_raw_text"), card) for offer, card in entries]
    questions += [offer_kind_question(offer.get("offer_raw_text"), None) for offer, _ in entries]
    questions += [terms_paragraph_question(offer.get("offer_raw_text")) for offer, _ in entries]
    questions += [price_only_question(offer.get("offer_raw_text")) for offer, _ in entries]
    questions += [regular_price_question(offer.get("offer_raw_text"), card) for offer, card in entries]
    names = [item.get("item_name") for offer, _ in entries for item in offer.get("items") or []
             if isinstance(item, dict) and item.get("item_name")]
    questions += [item_name_question(name) for name in names] + [member_target_question(name) for name in names]
    answers(questions)


ITEM_NAME_MAX_LENGTH = 60


def short_item_label(text: Any) -> str:
    """整句原文充当 item 名称时的短标签：折叠空白，超长时在单词边界截断，截断后括号不成对则去掉未闭合部分。"""
    label = re.sub(r"\s+", " ", str(text or "")).strip()
    if len(label) <= ITEM_NAME_MAX_LENGTH:
        return label
    label = label[:ITEM_NAME_MAX_LENGTH].rsplit(" ", 1)[0]
    if label.count("(") > label.count(")"):
        label = label[: label.rindex("(")]
    return label.strip(" ,;:-—|")


def _services_in(text: Any) -> set[str]:
    """文本中出现的枚举服务名；延迟导入以避免与 service_linking 循环依赖。"""
    from utils.service_recognition import scan_services
    return scan_services(text)


def multiple_services_reason(offer: Dict[str, Any]) -> str:
    """非 package 的 offer 一条只对应一个服务；原文里并列多个服务时返回原因，应拆成独立 offer。"""
    if offer.get("is_package") or offer.get("purchase_type") == "bundle":
        return ""
    return "multiple_services_in_offer" if len(_services_in(offer.get("offer_raw_text"))) > 1 else ""


_PRICE_WORD_RE = re.compile(r"[$%]|\b(?:off|free|save|discount|savings?|percent)\b", re.IGNORECASE)


_TRAILING_PRICE_PHRASE_RE = re.compile(r"\s+at\s+(?:standard|regular|member|everyday)\s+prices?\s*$", re.IGNORECASE)
_LEADING_QUANTITY_RE = re.compile(
    r"^(?:one|two|three|four|five|a|an|\d+)\s+(?:full\s+|single\s+)?(?:syringes?|vials?|units?|sessions?)\s+of\s+",
    re.IGNORECASE)


def clean_item_name(name: Any) -> str:
    """去掉名称两端的价格措辞与数量前缀（如 "at standard prices"、"one full syringe of"），保留服务或商品本身。"""
    text = str(name or "").strip()
    text = _TRAILING_PRICE_PHRASE_RE.sub("", text)
    return _LEADING_QUANTITY_RE.sub("", text).strip()


def _format_problem(text: str) -> str:
    """名称的结构问题（确定性检查）。"""
    if not text.strip():
        return "empty"
    if len(text) > ITEM_NAME_MAX_LENGTH:
        return "too_long"
    if re.search(r"[\r\n]", text):
        return "multiline"
    if _PRICE_WORD_RE.search(text):
        return "price_or_discount_words"
    if len(_services_in(text)) > 1:
        return "multiple_services"
    if text.count("(") != text.count(")"):
        return "unbalanced_parenthesis"
    if re.match(r"^\s*(?:\d+\)|[\)\(;:|.,-])", text):
        return "fragment_start"
    if re.search(r"[\s,;:|.-]$", text):
        return "trailing_punctuation"
    return ""


def item_name_problems(names: Sequence[Any]) -> list[str]:
    """item_name 必须是服务、产品或项目的短名称；每个名称有问题时给出原因，否则为空串。
    先做结构检查；结构合格的名称一起问决策模型：是名称，还是会员/活动/礼品卡，或是句子片段。"""
    texts = [str(name or "") for name in names]
    problems = [_format_problem(text) for text in texts]
    asked = [index for index, problem in enumerate(problems) if not problem]
    names_asked = [texts[index] for index in asked]
    for index, member, kind in zip(asked, member_targets(names_asked), item_name_kinds(names_asked)):
        problems[index] = "member_event_or_gift_card" if member else ("" if kind == ITEM_NAME else kind)
    return problems


def item_name_problem(name: Any) -> str:
    return item_name_problems([name])[0]


def non_promotable_reason(offer: Dict[str, Any], card: str | None = None) -> str:
    """offer 带有价格或折扣数值，但原文是残缺的片段、条款、会员预付或礼品卡优惠、常规价格，
    或折扣对象不是服务或商品时给出原因，否则返回空串。"""
    raw = str(offer.get("offer_raw_text") or "")
    bracketed = re.sub(r"(?m)^\s*\d+\)\s*", "", raw)
    if bracketed.count("(") != bracketed.count(")"):
        return "fragment_offer_text"
    # offer 原文本身必须是完整陈述（只有价格的 "$689" 不是，即使卡片里写了套餐内容）
    if price_only([raw])[0]:
        return "fragment_offer_text"
    # 卡片后追加的条款段落是条件证据（决策第 4 条），offer 原文应取自卡片正文
    if terms_paragraphs([raw])[0]:
        return TERMS_PARAGRAPH
    # 卡片条款写明价格就是常规（批量）价格时，所谓节省是相对单次价格的比较，不是促销
    if regular_prices([(raw, card)])[0]:
        return REGULAR_PRICE
    kind = offer_kind(raw, card)
    if kind in UNPROMOTABLE_KINDS:
        return kind
    # 折扣对象看全部 item 名称（名称有结构问题时同样要问对象是什么）
    names = [str(item.get("item_name") or "").strip() for item in offer.get("items") or [] if item.get("item_name")]
    if any(member_targets(names)):
        return "non_service_target"
    return ""


def filter_service_offers(offers: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    prefetch_offer_decisions([(offer, None) for offer in offers])
    return [offer for offer in offers if not should_exclude_from_offer_master(offer)]
