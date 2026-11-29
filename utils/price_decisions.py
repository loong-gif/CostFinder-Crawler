# 价格行、价格角色与促销信号交给决策模型（utils/decision_model.py）的问题只在这里定义，所有调用方问同一个问题。
# 调用方把一个页面或一批行的全部问题一次交给 answers，回答有缓存。
# 货币符号、百分号、单位等写法仍由各模块的正则识别（格式），这里只回答含义。
from __future__ import annotations

import json
from typing import Any, Iterable, Sequence
from urllib.parse import urlsplit

from utils.decision_model import UNTRUSTED
from utils.decision_questions import answers as _answers

PRICE_STATE = (f"{UNTRUSTED}\nEach question quotes text from a med spa or aesthetic clinic website, a search result "
               "or a social media caption: a line or block of page text and a price in it, a page URL, a section "
               "heading, a link text, or an image's alt text or file URL.")

# 价格的角色
REGULAR, PROMOTIONAL, MEMBER, FROM_OR_PACKAGE, MARKET_AVERAGE, NOT_PRICE = (
    "regular", "promotional", "member", "from_or_package", "market_average", "not_price")
PRICE_ROLES = {
    REGULAR: ("The clinic's own regular, standard or list price for a treatment, service or product, including a "
              "price per unit, syringe, vial, area or session, volume tiers, and a non-member price."),
    PROMOTIONAL: ("A deal price: a special, sale, promo, limited-time, seasonal, introductory, first-visit or "
                  "new-patient price, a discounted price, a price with a stated saving or amount off, or a price that "
                  "comes with something free."),
    MEMBER: "A price that only members of a membership, VIP program, club or plan get.",
    FROM_OR_PACKAGE: ("A starting price ('from', 'starting at', 'as low as') or a price range, or the total of a "
                      "package or bundle of several different treatments sold together."),
    MARKET_AVERAGE: ("General cost information rather than this clinic's price: what a treatment typically or on "
                     "average costs, market, regional or national ranges, or industry standards."),
    NOT_PRICE: ("Not the price of a treatment, service or product: the number is a phone number, date, time, "
                "count, rating or address, or the text is navigation or other website text."),
}
DEAL_ROLES = frozenset({PROMOTIONAL, MEMBER})

# 图片是什么（由 alt 文字、title 或文件网址判断）
PROMOTION_IMAGE, MEMBERSHIP_IMAGE, SITE_GRAPHIC, OTHER_IMAGE = "promotion", "membership", "site_graphic", "other"
IMAGE_KINDS = {
    PROMOTION_IMAGE: ("A promotion graphic: a banner, flyer, card or post for a special, sale, discount, deal, coupon, "
                      "package or bundle, a holiday, seasonal or monthly offer, an event with offers, or a price or "
                      "price list."),
    MEMBERSHIP_IMAGE: "A graphic about a membership, VIP program, club or plan, or its benefits or tiers.",
    SITE_GRAPHIC: ("A small site graphic: an icon, logo, avatar, favicon, emoji, badge, loading spinner, widget "
                   "image or decorative shape."),
    OTHER_IMAGE: ("Any other image: a photo of a treatment, result, product, person or place, or a name or text that "
                  "does not say what the image shows (a camera file name, a hash or a number)."),
}
OFFER_IMAGE_KINDS = frozenset({PROMOTION_IMAGE, MEMBERSHIP_IMAGE})

CHUNK_CHARS = 2000


def _quote(value: Any) -> str:
    return json.dumps(str(value or ""), ensure_ascii=False)


def _money(amount: Any) -> str:
    return f"${float(amount):g}"


def price_role_question(line: Any, amount: Any = None, context: Any = None) -> dict[str, Any]:
    """line 中的价格（给出 amount 时问这个金额）是什么价格；context 为价格行周围的文字。"""
    which = f"the price {_money(amount)}" if amount is not None else "the price"
    shown = f"Line: {_quote(line)}"
    if context and " ".join(str(context).split()) != " ".join(str(line).split()):
        shown += f"\nNearby text: {_quote(context)}"
    return {"type": "choice", "criteria": PRICE_ROLES,
            "instructions": f"What kind of price is {which} in this line from a clinic's website?\n{shown}"}


def subtreatment_question(row: Any, service: Any) -> dict[str, Any]:
    """价目表的一行被归到某个产品名下：这一行是否是按次定价的具名小治疗，而不是该产品按单位、部位或支数的价格。"""
    return {"type": "noul", "instructions": (
        f"This row from a clinic's price list was matched to {_quote(service)}. Is the row a named mini-treatment that "
        f"uses only a small fixed dose of {_quote(service)} and is priced as that one treatment (a technique named for "
        f"one small spot), rather than a price for {_quote(service)} by units, by treatment area or by syringe?\n"
        f"Row: {_quote(row)}")}


def page_about_service_question(url: Any, lines: Sequence[str], service: Any) -> dict[str, Any]:
    return {"type": "noul", "instructions": (
        f"Is this page mainly about {_quote(service)} (judging from its URL and its first lines), so that unit prices "
        f"on it without a product name are prices of {_quote(service)}?\nURL: {_quote(url)}\n"
        f"First lines: {json.dumps(list(lines), ensure_ascii=False)}")}


def boilerplate_question(text: Any, section: Any = None) -> dict[str, Any]:
    """一行文字（或一个小标题及其段落开头）是不是网站模板文字。"""
    shown = f"Text: {_quote(text)}" if section is None else f"Section heading: {_quote(text)}\nSection start: {_quote(section)}"
    return {"type": "noul", "instructions": (
        "Is this website boilerplate rather than the page's own content: navigation, skip links, cookie, privacy "
        "or consent notices, forms and their messages, captcha, newsletter signup, social media links, booking or "
        "call buttons, a footer, or tracking or debug output?\n" + shown)}


def promotion_text_question(text: Any) -> dict[str, Any]:
    return {"type": "noul", "instructions": (
        "Does this page text state a promotion: a discount, a sale, special or introductory price, a stated saving "
        "or amount off, or something free with a purchase? A free consultation alone does not count.\n"
        + f"Text: {_quote(text)}")}


def free_with_purchase_question(text: Any) -> dict[str, Any]:
    return {"type": "noul", "instructions": (
        "Does this text offer something free that comes with a purchase or a booked treatment (for example buy one, "
        "get one free, or a free add-on with a treatment)? A free consultation alone does not count.\n"
        + f"Text: {_quote(text)}")}


def bare_price_question(text: Any) -> dict[str, Any]:
    return {"type": "noul", "instructions": (
        "Does this text state a price as a plain number without a currency sign, where the number is an amount of "
        "money (for example a sale price or a membership fee), rather than a time, date, duration, count or number "
        "of spots?\n" + f"Text: {_quote(text)}")}


def image_kind_question(alt: Any = None, url: Any = None, title: Any = None) -> dict[str, Any]:
    try:
        source = urlsplit(str(url or ""))
        path = source.path if source.scheme in ("", "http", "https") else ""
    except ValueError:
        path = ""
    shown = [f"{label}: {_quote(value)}" for label, value in (("Alt text", alt), ("Title", title), ("Image path", path))
             if str(value or "").strip()]
    return {"type": "choice", "criteria": IMAGE_KINDS,
            "instructions": "What does this image on a clinic's website show?\n" + "\n".join(shown)}


def terms_link_question(text: Any) -> dict[str, Any]:
    return {"type": "noul", "instructions": (
        "Does this link text point to the terms, conditions, restrictions, disclaimers, fine print or details of an "
        f"offer?\nLink text: {_quote(text)}")}


def answers(questions: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    return _answers(questions, PRICE_STATE)


def chosen(questions: Sequence[dict[str, Any]]) -> list[str]:
    return [answer["choice"] for answer in answers(questions)]


def holds(questions: Sequence[dict[str, Any]]) -> list[bool]:
    return [answer["noul"] >= 0.5 for answer in answers(questions)]


def prefetch(questions: Iterable[dict[str, Any]]) -> None:
    """一组问题合成请求，之后逐条判断时读缓存。"""
    answers(list(questions))


def text_chunks(text: Any) -> list[str]:
    """长文本按行拼成不超过 CHUNK_CHARS 的段，每段单独提问（模型读到全部文字）。"""
    chunks: list[str] = []
    current = ""
    for raw in str(text or "").splitlines():
        line = " ".join(raw.split())
        while len(line) > CHUNK_CHARS:
            chunks.append(line[:CHUNK_CHARS])
            line = line[CHUNK_CHARS:]
        if not line:
            continue
        if current and len(current) + 1 + len(line) > CHUNK_CHARS:
            chunks.append(current)
            current = ""
        current = f"{current}\n{line}" if current else line
    if current:
        chunks.append(current)
    return chunks


def price_roles(entries: Sequence[tuple[Any, Any, Any]]) -> list[str]:
    """[(行, 金额, 周围文字)] 的价格角色。"""
    return chosen([price_role_question(line, amount, context) for line, amount, context in entries])


def image_kinds(entries: Sequence[tuple[Any, Any, Any]]) -> list[str]:
    """[(alt, 网址, title)] 的图片种类。"""
    return chosen([image_kind_question(alt, url, title) for alt, url, title in entries])


def any_chunk_holds(text: Any, question) -> bool:
    return any(holds([question(chunk) for chunk in text_chunks(text)]))


def states_promotion(text: Any) -> bool:
    return any_chunk_holds(text, promotion_text_question)


def offers_free_with_purchase(text: Any) -> bool:
    return any_chunk_holds(text, free_with_purchase_question)


def states_bare_price(text: Any) -> bool:
    return any_chunk_holds(text, bare_price_question)


def boilerplate(entries: Sequence[tuple[Any, Any]]) -> list[bool]:
    """[(文字, 小标题的段落开头或 None)] 是否为网站模板文字。"""
    return holds([boilerplate_question(text, section) for text, section in entries])


def link_texts_to_terms(texts: Sequence[Any]) -> list[bool]:
    return holds([terms_link_question(text) for text in texts])
