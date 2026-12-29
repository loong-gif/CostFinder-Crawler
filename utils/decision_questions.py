# offer 的问题共用同一段状态文本，offer 原文与所在卡片写在问题里：同一条 offer 在 offers 阶段、监控、修复与审计中
# 问到的是同一个问题，判断一致且只请求一次；一个页面的全部问题合成一次请求。
from __future__ import annotations

import json
import re
from typing import Any, Sequence

from utils.decision_model import UNTRUSTED, ask

OFFER_STATE = (f"{UNTRUSTED}\nEach question quotes text from a med spa or aesthetic clinic web page: an offer, an item "
               "name or a sentence, together with the card or list it appears in when known. In quoted text, ' | ' "
               "marks where separate lines, table cells or list items of the page were joined together.")

# 是什么 offer；promotion 之外的键就是拒绝原因（utils/offer_stage_spec.BENIGN_REASONS）
PROMOTION = "promotion"
OFFER_KINDS = {
    PROMOTION: ("A purchasable deal: a special or discounted price, a percent or dollar discount, a package or bundle "
                "price, or a free item or bonus received with a purchase, for treatments, services or products "
                "(including a discount on all services or on all products). A discount followed by a complete "
                "category noun phrase is sufficient, even across a line or cell separator. A conjunction leading "
                "into the target or an orphan condition is a fragment, not a complete category."),
    "consultation": "Only a consultation, assessment or evaluation is offered (free or priced), not a treatment.",
    "membership_plan": ("The fee for joining or keeping a membership, subscription or plan. A recurring fee "
                        "quoted together with included benefits or discounts describes the plan itself. "
                        "A treatment discount for members without a quoted plan fee remains a promotion."),
    "membership_term_offer": "An incentive for paying several membership months in advance or committing to a membership term.",
    "skincare_product": ("A price or discount on one particular retail skincare or beauty product that the customer "
                         "takes home (a serum, cream, sunscreen, cleanser or kit); not a treatment done at the clinic "
                         "(injections such as tox, Botox or fillers, lasers, facials) and not a discount on a whole product range."),
    "gift_card_offer": ("Buying a gift card, gift certificate or voucher, or a bonus or discount that comes with buying one; "
                        "also earning or redeeming loyalty points or a rewards program itself (for example points per "
                        "treatment), which is not a direct discount on a treatment."),
    "non_service_target": "A discount on a membership, VIP program, event or party rather than on a treatment, service or product.",
    "gift_only": "Something free or a reward (credit, points, a free add-on) with no purchase and no price stated.",
    "fragment_offer_text": ("Not a complete offer: pieces joined from a sentence, list or table that do not say on their "
                            "own what is discounted, for example a part starting with and, or, plus or a semicolon. "
                            "Choose this for a dangling clause even if a discount and a target are both present."),
}
# 条款段落与常规价格单独用是否题判断：作为种类选项时与 promotion 争概率（两者通常也重述了折扣）
TERMS_PARAGRAPH = "terms_paragraph_offer_text"
REGULAR_PRICE = "regular_price_not_promotion"
# 会员计划的权益行在问题里标明来源：会员权益列表中的价格是会员价
MEMBER_BENEFITS = "Member benefits list of a membership plan"

# item 名称：name 之外的键是 item_name_problem 的原因
ITEM_NAME = "name"
ITEM_NAME_KINDS = {
    ITEM_NAME: "A short name of a specific treatment, service, product, product range or package.",
    "generic_name": ("Only a word for a quantity or a unit of sale (for example 'Units', 'Session', 'Package' or "
                     "'Treatments') that does not name any kind of treatment, service or product."),
    "clause_fragment": ("A piece of a sentence rather than a name: for example 'a package of 8', 'JEUVEAU is available' "
                        "or a phrase starting with and, or, plus, including or excluding."),
}

# 卡片里的一句话对这条 offer 的作用
CONDITION = "condition"
SENTENCE_ROLES = {
    CONDITION: ("A restriction or requirement of the offer: eligibility (including new customers only or members "
                "only), validity dates, limits per person, minimum purchase, exclusions, what is included, or booking "
                "and redemption rules."),
    "not_condition": "Describes the treatment, its benefits or the price, or is marketing text, not a restriction.",
}


def _quoted(label: str, text: Any, card: str | None) -> str:
    quoted = f"{label}: {json.dumps(str(text or ''), ensure_ascii=False)}"
    if card and " ".join(card.split()) != " ".join(str(text or "").split()):
        quoted += f"\nCard it appears in: {json.dumps(card, ensure_ascii=False)}"
    return quoted


def _without_trailing_punctuation(text: str) -> str:
    """原文按标签拼接时，句末的标点会单独成为最后一段（"15% off | services | ."），判断种类时去掉，
    否则模型会把完整的 offer 当成残缺片段。中间的段落和 %、$ 等符号是价格的一部分，原样保留。"""
    return re.sub(r"(?:\s+\|\s+[.,;:!?…]+)+\s*$", "", text)


def business_scope_question(row: dict, evidence: str = "") -> dict:
    listing = {field: row.get(field) for field in ("name", "category", "website")}
    if evidence:
        listing["website_text"] = evidence
    source = "its listing and website excerpt" if evidence else "its Google Maps listing"
    return {"type": "choice", "criteria": {
        "related": "A med spa, cosmetic medical provider, aesthetic clinic or skin treatment provider.",
        "unrelated": "Clearly an unrelated industry, with no indication of providing aesthetic or skin treatments.",
        "uncertain": "The listing alone does not establish the scope of services, or the evidence conflicts.",
    }, "instructions": f"Classify this business from {source} only. "
                       "Do not infer services from the search query. " + json.dumps(listing, ensure_ascii=False)}


def offer_kind_question(text: Any, card: str | None = None) -> dict[str, Any]:
    raw = str(text or "")
    shown_card = card if card and card.split() != raw.split() else None
    return {"type": "choice", "criteria": OFFER_KINDS,
            "instructions": "What kind of offer is this?\n" + _quoted("Offer text", _without_trailing_punctuation(raw), shown_card)}


def member_target_question(name: Any) -> dict[str, Any]:
    """item 是不是会员、VIP、活动或礼品卡：与名称是否合格分开问，名称不合格（如整句）时同样要知道对象。"""
    return {"type": "noul", "instructions": (
        "Does this item refer to a membership, member tier, VIP program, event, party or gift card, or is it limited to "
        "members, non-members or VIP clients, instead of being only a treatment, service or product?\n"
        f"Item: {json.dumps(str(name or ''), ensure_ascii=False)}")}


def regular_price_question(text: Any, card: str | None = None) -> dict[str, Any]:
    return {"type": "noul", "instructions": (
        "Does the offer text or its card explicitly say that this price is the clinic's regular or standard "
        "(for example volume) price, so the stated savings are not a promotion?\n" + _quoted("Offer text", text, card))}


def price_only_question(text: Any) -> dict[str, Any]:
    """offer 原文必须是完整的陈述（AGENTS.md）：只看原文本身，卡片能补全的内容不算。"""
    return {"type": "noul", "instructions": (
        "Read on its own, without any card or heading around it, does this offer text give only a price, amount or "
        "discount and never say what it is for? Anything it applies to counts as saying what it is for: a treatment, "
        "service or services in general, product, package, unit, visit, purchase or event.\n"
        f"Offer text: {json.dumps(str(text or ''), ensure_ascii=False)}")}


def terms_paragraph_question(text: Any) -> dict[str, Any]:
    return {"type": "noul", "instructions": (
        "Is this text the terms and conditions paragraph of an offer (it states validity dates, how or where to buy, "
        "eligibility or limits), rather than the offer's short headline or description, even if it also restates "
        f"the discount?\nText: {json.dumps(str(text or ''), ensure_ascii=False)}")}


def item_name_question(name: Any) -> dict[str, Any]:
    return {"type": "choice", "criteria": ITEM_NAME_KINDS,
            "instructions": ("Is this a name for what an offer sells?\n"
                             f"Name: {json.dumps(str(name or ''), ensure_ascii=False)}")}


def sentence_role_question(sentence: str, offer_text: Any = None) -> dict[str, Any]:
    about = f"the offer {json.dumps(str(offer_text), ensure_ascii=False)}" if offer_text else "an offer"
    return {"type": "choice", "criteria": SENTENCE_ROLES,
            "instructions": f"What does this sentence say about {about}?\nSentence: {json.dumps(sentence, ensure_ascii=False)}"}


def customer_flag_question(requirement: str) -> dict[str, Any]:
    """条件只写新客或会员限制时与布尔字段 is_new_customer_required / is_membership_required 重复。"""
    return {"type": "noul", "instructions": (
        "Does this requirement say nothing more than that the offer is for new or first-time customers, or that "
        f"membership is required?\nRequirement: {json.dumps(requirement, ensure_ascii=False)}")}


def new_customer_question(text: str) -> dict[str, Any]:
    return {"type": "noul", "instructions": ("Is this offer only for new or first-time patients, clients or customers? "
                                             "A limit to new patients of a kind of service (for example new "
                                             "<service> patients) is also a new customer restriction.\n"
                                             + _quoted("Offer and terms", text, None))}


def section_new_customer_question(text: str, section: str) -> dict[str, Any]:
    """offer 本身没写新客限制时，页面标题与 offer 上方的区块标题（"First Time Specials"）是否把它限定为新客。"""
    return {"type": "noul", "instructions": (
        "Is this offer only for new or first-time patients, clients or customers? Besides the offer, you get the page "
        "title and the lines shown above the offer on the page; a title or section heading there applies to the "
        "offers listed under it.\n" + _quoted("Offer and terms", text, None)
        + f"\nPage title and lines above the offer: {json.dumps(section, ensure_ascii=False)}")}


def membership_question(text: str) -> dict[str, Any]:
    return {"type": "noul", "instructions": ("Does this offer require being a member (a membership, VIP program, club or plan)?\n"
                                             + _quoted("Offer and terms", text, None))}


def eligibility_change_question(previous: str, current: str, required: bool) -> dict[str, Any]:
    eligibility = "membership is required" if required else "non-members are explicitly eligible"
    return {"type": "noul", "instructions": (
        f"Does the current quote explicitly establish that {eligibility} for this same offer, "
        "changing its previous eligibility? Answer false for silence, unrelated benefits, "
        "unchanged terms or an additional separate offer.\n"
        f"Previous quote: {json.dumps(previous)}\nCurrent quote: {json.dumps(current)}")}


def sale_amount_question(text: str) -> dict[str, Any]:
    return {"type": "noul", "instructions": (
        "Does the first dollar amount state the current sale price of the offered service or package? "
        "A deposit, fee, installment, regular price or savings amount does not qualify. "
        "A service title followed by a standalone amount and then a savings line is a price card. "
        "The standalone amount is the total sale price even if a session count follows the savings. "
        "Reject unrelated charges or ambiguous amounts. "
        "A subsequent savings label alone is insufficient.\n"
        f"Offer text: {json.dumps(text)}")}


def promo_price_question(text: str) -> dict[str, Any]:
    return {"type": "noul", "instructions": ("Does the text identify a promotional price through a special, sale, "
                                             "introductory, first-visit or member rate, a free add-on or a stated saving? "
                                             "A price and a quantity of sessions or a package alone are insufficient.\n"
                                             + _quoted("Offer text", text, None))}


def answers(questions: Sequence[dict[str, Any]], state: str = OFFER_STATE) -> list[dict[str, Any]]:
    """同一状态文本的一组问题合成请求（相同的问题只问一次），按输入顺序返回回答。"""
    unique: dict[str, dict[str, Any]] = {}
    names = []
    for question in questions:
        name = json.dumps(question, sort_keys=True, ensure_ascii=False)
        unique.setdefault(name, question)
        names.append(name)
    keyed = {f"q{index}": name for index, name in enumerate(unique)}
    replies = ask(state, {key: unique[name] for key, name in keyed.items()}) if keyed else {}
    by_name = {name: replies[key] for key, name in keyed.items()}
    return [by_name[name] for name in names]


def chosen(questions: Sequence[dict[str, Any]]) -> list[str]:
    return [answer["choice"] for answer in answers(questions)]


def holds(questions: Sequence[dict[str, Any]]) -> list[bool]:
    return [answer["noul"] >= 0.5 for answer in answers(questions)]


def offer_kinds(entries: Sequence[tuple[Any, str | None]]) -> list[str]:
    return chosen([offer_kind_question(text, card) for text, card in entries])


def offer_kind(text: Any, card: str | None = None) -> str:
    return offer_kinds([(text, card)])[0]


def price_only(texts: Sequence[Any]) -> list[bool]:
    return holds([price_only_question(text) for text in texts])


def regular_prices(entries: Sequence[tuple[Any, str | None]]) -> list[bool]:
    return holds([regular_price_question(text, card) for text, card in entries])


def terms_paragraphs(texts: Sequence[Any]) -> list[bool]:
    return holds([terms_paragraph_question(text) for text in texts])


def item_name_kinds(names: Sequence[Any]) -> list[str]:
    return chosen([item_name_question(name) for name in names])


def member_targets(names: Sequence[Any]) -> list[bool]:
    return holds([member_target_question(name) for name in names])


def only_customer_flag(requirement: str) -> bool:
    return holds([customer_flag_question(requirement)])[0]


def requires_new_customer(text: str) -> bool:
    return holds([new_customer_question(text)])[0]


def section_requires_new_customer(text: str, section: str) -> bool:
    return holds([section_new_customer_question(text, section)])[0]


def requires_membership(text: str) -> bool:
    return holds([membership_question(text)])[0]


def states_promo_price(text: str) -> bool:
    return holds([promo_price_question(text)])[0]
