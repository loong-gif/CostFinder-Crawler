# 服务、服务类别与会员相关的决策模型问题只在这里定义。
# 与 offer 的问题（utils/decision_questions.py）共用同一段状态文本：同一批名称或 offer 的问题合成一次请求。
from __future__ import annotations

import json
from typing import Any, Collection, Mapping, Sequence

from utils.decision_questions import answers, chosen, holds


def _quoted(label: str, text: Any) -> str:
    return f"{label}: {json.dumps(str(text or ''), ensure_ascii=False)}"


# 服务名称是什么：service 之外的键是 align_service_names 的 nonservice 标签
SERVICE = "service"
SERVICE_NAME_KINDS = {
    SERVICE: ("A treatment, service or product, or a package of them, possibly with a price word, an area or a "
              "brand in it."),
    "membership": "A membership, membership tier, VIP program, club or subscription plan itself.",
    "promotion": ("Only a label for a promotion, special, rewards or loyalty program, points or sign-up bonus that "
                  "does not name which treatment, service or product it applies to."),
    "gift_card": "A gift card, gift certificate or voucher, or a giveaway or contest.",
    "consultation": "Only a consultation, assessment or evaluation, not a treatment.",
    "model_call": "A model call: the clinic asks for models to receive a treatment.",
}


def service_name_kind_question(name: Any) -> dict[str, Any]:
    return {"type": "choice", "criteria": SERVICE_NAME_KINDS,
            "instructions": "What does this service name from a clinic's price list or offer name?\n" + _quoted("Name", name)}


def service_name_kinds(names: Sequence[Any]) -> list[str]:
    return chosen([service_name_kind_question(name) for name in names])


# 注射类治疗：数量或名称属于肉毒素还是填充剂
NEUROTOXIN = "neurotoxin"
DERMAL_FILLER = "dermal_filler"
INJECTABLE_KINDS = {
    NEUROTOXIN: ("A neurotoxin (wrinkle relaxer) treatment such as Botox, Dysport, Xeomin, Jeuveau or Daxxify: "
                 "injections that relax muscles, sold by units or by treatment area."),
    DERMAL_FILLER: ("A dermal filler treatment: hyaluronic acid filler injected to add volume or reshape lips, "
                    "cheeks, chin, jawline, under eyes or nose, sold by syringes."),
    "other": ("Another treatment, service or product, or the text does not show whether it is a neurotoxin or a "
              "dermal filler."),
}


def injectable_question(text: Any, quantity: Any = None) -> dict[str, Any]:
    """名称或 offer item 指的是肉毒素还是填充剂；给出数量时按数量的计量方式判断。"""
    if quantity is None:
        return {"type": "choice", "criteria": INJECTABLE_KINDS,
                "instructions": "Which kind of treatment does this name refer to?\n" + _quoted("Name", text)}
    return {"type": "choice", "criteria": INJECTABLE_KINDS, "instructions": (
        "An offer item comes with this quantity. Which kind of treatment is the quantity an amount of? Neurotoxin "
        "is usually counted in units (tens of units per treatment), dermal filler in one or a few syringes.\n"
        f"Quantity: {json.dumps(quantity)}\n" + _quoted("Text", text))}


def injectable_kinds(entries: Sequence[tuple[Any, Any]]) -> list[str]:
    return chosen([injectable_question(text, quantity) for text, quantity in entries])


# 服务类别（utils/service_category_lookup.CANONICAL_SERVICE_CATEGORIES）；unknown 表示名称看不出是哪一类。
# 以单个品牌命名的旧类别 Ultherapy、CoolSculpting 不作选项：这两个服务归入 Skin Treatments 与 Body
UNKNOWN_CATEGORY = "unknown"
SERVICE_CATEGORY_DESCRIPTIONS = {
    "Fillers & Other Injectables": ("Dermal fillers and other non-neurotoxin injectables: hyaluronic acid fillers, "
                                    "Sculptra, Radiesse, Kybella, Skinvive, thread lifts, filler dissolving."),
    "Neurotoxins": "Neurotoxin (wrinkle relaxer) injections: Botox, Dysport, Xeomin, Jeuveau, Daxxify, lip flip.",
    "Facial": "Facials, Hydrafacial and dermaplaning.",
    "Microneedling": "Microneedling, including RF microneedling such as Morpheus8 or SkinPen.",
    "Laser Hair Removal": "Laser hair removal on any body area.",
    "Skin Treatments": ("Other skin treatments: skin tightening (Ultherapy, Forma), PRP, PRF, exosomes, "
                        "microdermabrasion and resurfacing that is not a laser."),
    "Package": "A package, bundle or combination of several different treatments sold together.",
    "Others": ("A treatment that fits none of the other categories, such as IV therapy, NAD+, vitamin injections, "
               "weight loss or hormone therapy."),
    "Laser": "Laser and light treatments other than hair or tattoo removal: IPL, photofacial, resurfacing lasers.",
    "Skincare Product": "Retail skincare or beauty products the customer takes home.",
    "Permanent Makeup": "Permanent makeup: microblading, brows, lip blush, eyeliner.",
    "Nail Services": "Manicures, pedicures and other nail services.",
    "Chemical Peel": "Chemical peels.",
    "Laser Tattoo Removal": "Tattoo removal.",
    "Body": "Body contouring and fat reduction: CoolSculpting, Emsculpt.",
    "Gift Card": "Gift cards and gift certificates.",
    "Massage": "Massages.",
    "Acupuncture": "Acupuncture.",
    "New Guest Offers": "An offer only for new guests or first-time clients that names no specific treatment.",
    "Hair Restoration": "Hair restoration and hair loss treatments.",
    "Waxing": "Waxing.",
    "Spa": "Spa services that are not facials, massages, nails or waxing.",
    "Add-on": "An add-on to another treatment.",
}
_CATEGORY_UNKNOWN_DESCRIPTION = "The name does not say what kind of treatment, service or product it is."


def service_category_question(name: Any) -> dict[str, Any]:
    criteria = {**SERVICE_CATEGORY_DESCRIPTIONS, UNKNOWN_CATEGORY: _CATEGORY_UNKNOWN_DESCRIPTION}
    return {"type": "choice", "criteria": criteria, "instructions": (
        "Which category does this service from a clinic's price list or offer belong to? Choose the most specific "
        "category for the treatment named.\n" + _quoted("Service name", name))}


def service_categories(names: Sequence[Any]) -> list[str]:
    return chosen([service_category_question(name) for name in names])


def category_heading_question(label: Any) -> dict[str, Any]:
    """类别字段里写的是营销标题、护肤目标或推荐商品栏目，不是一种治疗。"""
    return {"type": "noul", "instructions": (
        "This text was given as the category of a service on a clinic's page. Is it a marketing heading, a skin-care "
        "goal or routine step, or a featured product heading, rather than the name of a kind of treatment, service "
        "or product?\n" + _quoted("Category text", label))}


def category_headings(labels: Sequence[Any]) -> list[bool]:
    return holds([category_heading_question(label) for label in labels])


def unlisted_service_question(item_name: Any, offer_text: Any, services: Sequence[str]) -> dict[str, Any]:
    """item 是一种枚举里没有的具体治疗或设备：不能映射到名称相近的枚举值。"""
    return {"type": "noul", "instructions": (
        "Does this offer item name a specific treatment, device or procedure that is not any of the listed services? "
        "Answer yes when it is a different treatment or device that only resembles a listed one or treats a "
        "condition no listed service names; answer no when it is a listed service under another wording or when "
        "it names no specific treatment.\n"
        f"Listed services: {', '.join(services)}\n" + _quoted("Item", item_name) + "\n" + _quoted("Offer text", offer_text))}


def unlisted_services(entries: Sequence[tuple[Any, Any]], services: Sequence[str]) -> list[bool]:
    return holds([unlisted_service_question(item, text, services) for item, text in entries])


# offer item 是服务枚举（clinic_service_name_enum）里的哪一个；通用名称只在原文没写出同族具体名称时成立
SERVICE_NONE = "none"
SERVICE_MULTIPLE = "multiple"


def service_choice_question(item_name: Any, offer_text: Any, services: Sequence[str],
                            specific: Mapping[str, Collection[str]]) -> dict[str, Any]:
    criteria = {name: (f"{name}, when the text names none of the more specific options "
                       f"{', '.join(sorted(specific[name]))}." if name in specific else f"{name}.")
                for name in services}
    criteria[SERVICE_MULTIPLE] = "The item bundles several different services from the options."
    criteria[SERVICE_NONE] = "The item and its offer text clearly identify no option."
    return {"type": "choice", "criteria": criteria, "instructions": (
        "Which one service from the options does this promotion item refer to? Use only the given text.\n"
        + _quoted("Item", item_name) + "\n" + _quoted("Offer text", offer_text))}


def service_choices(entries: Sequence[tuple[Any, Any]], services: Sequence[str],
                    specific: Mapping[str, Collection[str]]) -> list[str]:
    return chosen([service_choice_question(item, text, services, specific) for item, text in entries])


def package_price_question(text: Any) -> dict[str, Any]:
    return {"type": "noul", "instructions": (
        "Is the Botox price in this excerpt a package or bundle total (a price for a set number of units or for "
        "several treatments together) rather than a price per unit, area, syringe or vial?\n" + _quoted("Excerpt", text))}


def package_prices(texts: Sequence[Any]) -> list[bool]:
    return holds([package_price_question(text) for text in texts])


# 会员最低承诺期（月）：none 表示没有写明
NO_COMMITMENT = "none"
COMMITMENT_MONTHS = (1, 2, 3, 4, 6, 9, 12, 18, 24, 36)


def commitment_question(benefits: Sequence[Any]) -> dict[str, Any]:
    criteria = {NO_COMMITMENT: "The text states no minimum membership term, commitment or contract length."}
    criteria.update({str(months): f"A minimum term, commitment or contract of {months} month{'s' * (months > 1)}."
                     for months in COMMITMENT_MONTHS})
    text = " | ".join(str(value) for value in benefits)
    return {"type": "choice", "criteria": criteria, "instructions": (
        "How long a minimum commitment does this membership require (a minimum number of months the member must "
        "stay or pay, or a contract length)? A year is 12 months.\n" + _quoted("Membership benefits and terms", text))}


def commitment_months_list(benefit_lists: Sequence[Sequence[Any]]) -> list[int | None]:
    """每组会员权益与条款写明的最低承诺月数；没有写明或权益为空时为 None。"""
    asked = [index for index, benefits in enumerate(benefit_lists) if any(str(value).strip() for value in benefits)]
    months: list[int | None] = [None] * len(benefit_lists)
    for index, answer in zip(asked, chosen([commitment_question(benefit_lists[index]) for index in asked])):
        months[index] = None if answer == NO_COMMITMENT else int(answer)
    return months


def membership_benefits(row: Mapping[str, Any]) -> list[Any]:
    """clinic_memberships.benefits 统一成列表（单个字符串视为一条）。"""
    benefits = row.get("benefits") or []
    return [benefits] if isinstance(benefits, str) else list(benefits)


def prefetch(questions: Sequence[Mapping[str, Any]]) -> None:
    """一组问题合成请求，之后逐条判断时读缓存。"""
    answers([dict(question) for question in questions])
