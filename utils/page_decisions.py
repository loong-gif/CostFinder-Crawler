"""页面与网址的语义判断交给决策模型（utils/decision_model.py），问题只在这里定义。

网址的页面种类只看 URL：促销、会员、价格、服务、文章或其他页面，所有调用方问同一个问题、得到同一个答案。
其余问题判断页面属于哪家分店、页面上的一行文字是什么。调用方把一个站点或一个页面的全部问题一次交给这里，
问题按 MAX_QUESTIONS 分组并行请求；回答有缓存，之后逐条判断时不再请求。
"""
from __future__ import annotations

import json
from typing import Any, Iterable, Mapping, Sequence

from utils.decision_model import MAX_QUESTIONS, UNTRUSTED, ask_many
from utils.source_url import source_url_key

PAGE_STATE = (f"{UNTRUSTED}\nEach question is about a web page of a med spa or aesthetic clinic website: its URL and, "
              "when known, its title, search snippet or lines of its text. Questions that say 'judging only from the "
              "URL' must be answered from the words in the URL's host, path and query alone.")

PROMOTION, MEMBERSHIP, PRICING, SERVICE, ARTICLE, OTHER = "promotion", "membership", "pricing", "service", "article", "other"
PAGE_KINDS = {
    PROMOTION: ("A page of the clinic's current specials, promotions, deals, offers, discounts, coupons, sales, "
                "packages or bundles, seasonal or holiday offers (for example Black Friday), new-client offers, events "
                "with offers, rewards or loyalty programs, or one product or package sold at a promotional price."),
    MEMBERSHIP: ("A page about joining a membership, subscription, club or VIP program, or a prepaid treatment bank "
                 "(for example a Botox bank)."),
    PRICING: "The clinic's price list, pricing page, rates, costs, fees or a service menu with prices.",
    SERVICE: ("A page about one treatment, service or product, a category of treatments or products, or the list of "
              "services, treatments or products."),
    ARTICLE: ("A blog post, news or press item, article, guide, FAQ or comparison written to inform readers, whatever "
              "its topic (including a post announcing specials or prices): pages under a blog, news or articles "
              "section, and paths that read like a sentence-long title."),
    OTHER: ("Any other page: home, about, team, specialist or provider profile, contact, locations, booking or "
            "appointment, gallery, reviews, careers or policies."),
}
OFFER_PAGE_KINDS = (PROMOTION, MEMBERSHIP, PRICING)

# 一个页面的价格证据说明它是哪种 offer 页面
PAGE_OFFER_KINDS = {
    PROMOTION: ("The page offers discounts or deals: percent or dollar savings, sale prices, specials, introductory or "
                "first-visit prices, bundles or free items with a purchase."),
    MEMBERSHIP: ("The page offers a membership, subscription or VIP plan with a recurring fee, or prices that only "
                 "members get."),
    PRICING: "The page lists the clinic's regular prices for treatments, without discounts or plans.",
}

# 促销内容的一段文字是什么
OFFER_TEXT, OFFER_DETAIL, BOILERPLATE, GARBLED = "price_or_discount", "offer_detail", "boilerplate", "garbled"
SEGMENT_KINDS = {
    OFFER_TEXT: ("States a price, a discount or saving, something free with a purchase, or a member price or benefit "
                 "of the clinic's offer."),
    OFFER_DETAIL: ("Other readable information about an offer or promotion: its name, the treatment or product it is "
                   "for, a description, conditions or dates."),
    BOILERPLATE: ("Website text that is not about an offer: consent, SMS or privacy notices, captcha text, navigation, "
                  "buttons or calls to action (book now, shop here, learn more, skip to content), headers or footers."),
    GARBLED: ("Text misread from an image or broken by extraction: words run together, wrong letters or digits inside "
              "words, or pieces that cannot be read as a phrase."),
}


def _quote(value: Any) -> str:
    return json.dumps(str(value or ""), ensure_ascii=False)


def _url(url: Any) -> str:
    """同一地址的不同写法（协议、www、末尾斜杠、跟踪参数）问同一个问题。"""
    return source_url_key(url)


def url_kind_question(url: Any) -> dict[str, Any]:
    return {"type": "choice", "criteria": PAGE_KINDS,
            "instructions": f"Judging only from the URL, what kind of page is this?\nURL: {_quote(_url(url))}"}


def article_offer_question(url: Any) -> dict[str, Any]:
    return {"type": "noul", "instructions": (
        "Judging only from the URL, is this blog post or article about the clinic's own specials, promotions, "
        f"offers, membership or prices?\nURL: {_quote(_url(url))}")}


def search_hit_question(url: Any, title: Any, description: Any) -> dict[str, Any]:
    return {"type": "noul", "instructions": (
        "Does this search result show a page with the clinic's own specials, promotions, discounts, packages, "
        f"membership plans or prices?\nURL: {_quote(_url(url))}\nTitle: {_quote(title)}\nSnippet: {_quote(description)}")}


def priced_item_question(line: Any) -> dict[str, Any]:
    return {"type": "noul", "instructions": (
        "Does this line from the page name a specific treatment, service, product or membership plan (for example a "
        f"toxin, filler, laser, facial, peel or weight-loss treatment)?\nLine: {_quote(line)}")}


def page_offer_kind_question(url: Any, lines: Sequence[str]) -> dict[str, Any]:
    return {"type": "choice", "criteria": PAGE_OFFER_KINDS, "instructions": (
        "Judging from the URL and the price lines found on the page, what does the page offer?\n"
        f"URL: {_quote(_url(url))}\nPrice lines: {json.dumps(list(lines), ensure_ascii=False)}")}


def cost_article_question(url: Any, lines: Sequence[str]) -> dict[str, Any]:
    return {"type": "noul", "instructions": (
        "Is this page an educational article about what a treatment costs in general, quoting typical, average or "
        "market price ranges, rather than stating the clinic's own prices or offers?\n"
        f"URL: {_quote(_url(url))}\nPrice lines: {json.dumps(list(lines), ensure_ascii=False)}")}


def other_branch_question(page: Mapping[str, Any], business: Mapping[str, Any]) -> dict[str, Any]:
    """page: url、title、description；business: name、city、address（缺少的字段不写进问题）。"""
    shown = [f"URL: {_quote(_url(page.get('url')))}"]
    shown += [f"Page {key}: {_quote(page.get(key))}" for key in ("title", "description") if page.get(key)]
    shown += [f"Business {key}: {_quote(business.get(key))}" for key in ("name", "city", "address") if business.get(key)]
    return {"type": "noul", "instructions": (
        "Is this page specifically for a branch or location of the business in another city than the business "
        "below (its URL or title names that other city or branch), rather than for this business's own location "
        "or for the brand as a whole?\n" + "\n".join(shown))}


def elsewhere_only_question(line: Any, city: str) -> dict[str, Any]:
    return {"type": "noul", "instructions": (
        f"Does this line say that a membership plan is offered only at one location that is not in {_quote(city)}?"
        f"\nLine: {_quote(line)}")}


def segment_kind_question(text: Any) -> dict[str, Any]:
    return {"type": "choice", "criteria": SEGMENT_KINDS,
            "instructions": f"What is this text taken from a clinic's promotion page?\nText: {_quote(text)}"}


def answers(questions: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """一组问题（相同的问题只问一次）按 MAX_QUESTIONS 分组并行请求，按输入顺序返回回答。"""
    unique: dict[str, dict[str, Any]] = {}
    names = []
    for question in questions:
        name = json.dumps(question, sort_keys=True, ensure_ascii=False)
        unique.setdefault(name, question)
        names.append(name)
    ordered = list(unique)
    groups = [ordered[start:start + MAX_QUESTIONS] for start in range(0, len(ordered), MAX_QUESTIONS)]
    replies = ask_many([(PAGE_STATE, {f"q{index}": unique[name] for index, name in enumerate(group)})
                        for group in groups])
    by_name = {name: reply[f"q{index}"] for group, reply in zip(groups, replies) for index, name in enumerate(group)}
    return [by_name[name] for name in names]


def _chosen(questions: Sequence[dict[str, Any]]) -> list[str]:
    return [answer["choice"] for answer in answers(questions)]


def _holds(questions: Sequence[dict[str, Any]]) -> list[bool]:
    return [answer["noul"] >= 0.5 for answer in answers(questions)]


def url_kinds(urls: Iterable[Any]) -> list[str]:
    return _chosen([url_kind_question(url) for url in urls])


def url_kind(url: Any) -> str:
    return url_kinds([url])[0]


def article_offers(urls: Sequence[Any]) -> list[bool]:
    return _holds([article_offer_question(url) for url in urls])


def search_hits_offer(hits: Sequence[tuple[Any, Any, Any]]) -> list[bool]:
    return _holds([search_hit_question(url, title, description) for url, title, description in hits])


def name_priced_items(lines: Sequence[Any]) -> list[bool]:
    return _holds([priced_item_question(line) for line in lines])


def page_offer_kind(url: Any, lines: Sequence[str]) -> str:
    return _chosen([page_offer_kind_question(url, lines)])[0]


def is_cost_article(url: Any, lines: Sequence[str]) -> bool:
    return _holds([cost_article_question(url, lines)])[0]


def other_branch_pages(entries: Sequence[tuple[Mapping[str, Any], Mapping[str, Any]]]) -> list[bool]:
    return _holds([other_branch_question(page, business) for page, business in entries])


def is_other_branch_page(page: Mapping[str, Any], business: Mapping[str, Any]) -> bool:
    return other_branch_pages([(page, business)])[0]


def offered_only_elsewhere(lines: Sequence[Any], city: str) -> list[bool]:
    return _holds([elsewhere_only_question(line, city) for line in lines])


def segment_kinds(texts: Sequence[Any]) -> list[str]:
    return _chosen([segment_kind_question(text) for text in texts])
