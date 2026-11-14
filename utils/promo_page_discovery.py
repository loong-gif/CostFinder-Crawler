"""Find new promotion / membership pages from a site map and keep only pages with real price evidence.

页面种类（看 URL）、单价行是否指向具体服务、页面是哪种 offer 页面由决策模型判断（utils/page_decisions.py）；
价格、折扣、日期的格式与可见性检查是确定性的。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Mapping, Optional, Set, Tuple
from html.parser import HTMLParser
from urllib.parse import urljoin, urlparse

from utils.crawler_visibility import CSS_UNCERTAIN_REASONS, assess_page
from utils.firecrawl_scrape_raw_db import canonical_scrape_url
from utils.page_decisions import (
    ARTICLE, MEMBERSHIP, OFFER_PAGE_KINDS, PROMOTION, article_offers, name_priced_items, page_offer_kind,
    search_hits_offer, url_kinds)

# 不是内容页的路径：站点结构、账户与购物流程、条款与政策、静态文件
EXCLUDED_PATH_RE = re.compile(
    r"/(tag|category|author|feed|wp-content|wp-json|cart|checkout|account|login|privacy|terms|careers?|jobs?|"
    r"sitemap|cdn-cgi|rsvp|registration|[a-z-]*terms[a-z-]*|conditions|policy|policies)(/|$)|"
    r"(?:rsvp|registration|terms-and-conditions)[a-z-]*$|\.(pdf|jpe?g|png|gif|webp|svg|css|js|xml|zip|mp4)$", re.I)

AMOUNT_RE = re.compile(r"\$\s?\d{1,3}(?:,\d{3})*(?:\.\d{2})?|\b\d{1,5}(?:\.\d{2})?\s?(?:usd|dollars)\b", re.I)
PERCENT_OFF_RE = re.compile(r"\b\d{1,2}\s?%\s?(?:off|discount|savings?)|\bsave\s+(?:up to\s+)?\d{1,2}\s?%", re.I)
AMOUNT_OFF_RE = re.compile(r"\$\s?\d+(?:\.\d{2})?\s?(?:off|discount|savings?|rebate|credit)|"
                           r"\bsave\s+(?:up to\s+)?\$\s?\d+", re.I)
# compare-at pricing: "Regular price ~$600~ Sale price $420", "was $600 now $420", struck-through amounts
SALE_PRICE_RE = re.compile(
    r"sale\s+price\s*:?\s*(?:from\s+)?\$\s?\d|\bwas\s+\$\s?\d+.{0,25}\bnow\s+\$\s?\d+|"
    r"~{1,2}\s*\$\s?\d[\d,.]*[^~\n]{0,12}~{1,2}|"
    r"(?:regular|original|compare[- ]at)\s+price.{0,40}\$\s?\d+.{0,60}\b(?:sale|now)\b", re.I)
BOGO_RE = re.compile(r"\bbuy\s+\d+.{0,30}\bget\b|\bbogo\b|\b2\s?for\s?1\b", re.I)
UNIT_PRICE_RE = re.compile(r"\$\s?\d+(?:\.\d{2})?\s?(?:/|per|each|a)\s?(?:unit|syringe|vial|session|treatment|area|month|mo|visit|"
                           r"cc|ml|week|yr|year)|\b(?:starting|starts?|from|only|just)\s+(?:at\s+)?\$\s?\d+|"
                           # 数量打包价："20 Units of TOXIN for $150"、"$150 for first 20 units"
                           r"\b\d+\s+units?\b[^$\n]{0,30}\bfor\s+(?:only\s+)?\$\s?\d+|"
                           r"\$\s?\d+\s+for\s+(?:the\s+|your\s+)?(?:first\s+)?\d+\s+units?\b", re.I)
MONTHLY_RE = re.compile(r"\$\s?\d+(?:\.\d{2})?\s?(?:/|per|a)\s?(?:month|mo)\b|\bmonthly\b.{0,40}\$\s?\d+|\$\s?\d+.{0,40}\bmonthly\b", re.I)
MIN_PLAUSIBLE_AMOUNT = 5
MAX_PLAUSIBLE_AMOUNT = 20000
# 可见性由 HTML 与 CSS 判定不了时，页面标为待复核
REVIEW_VISIBILITY_REASONS = CSS_UNCERTAIN_REASONS | {"thin_visible_text", "script_heavy_page"}


@dataclass(frozen=True)
class OfferAssessment:
    valid: bool
    kind: str  # "promotion" | "membership" | "pricing" | ""
    needs_review: bool
    evidence: Tuple[str, ...]
    reasons: Tuple[str, ...]


def registrable_root(host: str) -> str:
    parts = [p for p in host.lower().split(".") if p]
    return ".".join(parts[-2:]) if len(parts) >= 2 else host.lower()


def _host(url: str) -> str:
    host = (urlparse(url).hostname or "").lower()
    return host[4:] if host.startswith("www.") else host


_LANG_PREFIX = re.compile(r"^/([a-z]{2}(?:-[a-z]{2})?)/", re.I)


def _offer_kinds(urls: List[str], allow_blog: bool) -> List[str]:
    """每个 URL 的 offer 页面种类（promotion / membership / pricing），不是 offer 页面时为空串。
    allow_blog 时讲本诊所 offer 的文章按促销页处理。一个站点的全部 URL 一起问。"""
    kinds = [kind if kind in OFFER_PAGE_KINDS or kind == ARTICLE else "" for kind in url_kinds(urls)]
    articles = [index for index, kind in enumerate(kinds) if kind == ARTICLE]
    offering = article_offers([urls[index] for index in articles]) if allow_blog else [False] * len(articles)
    for index, offers in zip(articles, offering):
        kinds[index] = PROMOTION if offers else ""
    return kinds


def candidate_urls(
    website: str,
    mapped: Iterable[str],
    *,
    known: Set[str] = frozenset(),
    allow_blog: bool = False,
    limit: int = 10,
) -> List[Dict[str, str]]:
    """Same-site URLs that look like a promotion, membership or price page and that are new to us."""
    root = registrable_root(_host(canonical_scrape_url(website)))
    urls: List[str] = []
    mapped = list(mapped)
    all_urls = {canonical_scrape_url(m) for m in mapped}
    for raw in mapped:
        url = canonical_scrape_url(raw)
        if not url or url in urls or url in known:
            continue
        lang = _LANG_PREFIX.match(urlparse(url).path or "")
        if lang:  # /es/pages/deals duplicates /pages/deals when both are mapped
            bare = url.replace(f"/{lang.group(1)}/", "/", 1)
            if bare in all_urls or bare.rstrip("/") in all_urls:
                continue
        host = _host(url)
        if not host or registrable_root(host) != root:
            continue
        path = urlparse(url).path or "/"
        if path == "/" or EXCLUDED_PATH_RE.search(path):
            continue
        urls.append(url)
    found = [{"url": url, "kind_hint": kind} for url, kind in zip(urls, _offer_kinds(urls, allow_blog)) if kind]
    order = {"promotion": 0, "membership": 1, "pricing": 2}
    found.sort(key=lambda c: (order[c["kind_hint"]], len(c["url"])))
    return found[:limit]


def _amounts(text: str) -> List[float]:
    values = []
    for match in AMOUNT_RE.finditer(text):
        digits = re.sub(r"[^\d.]", "", match.group(0).replace("usd", "").replace("dollars", ""))
        try:
            values.append(float(digits))
        except ValueError:
            continue
    return values


def assess_offer_page(markdown: str, raw_html: Optional[str], *, page_url: str,
                      stylesheets: Mapping[str, Optional[str]]) -> OfferAssessment:
    """A page is valid only when it states a real discount or price tied to a service or plan.

    Evidence lines must also appear in the page's visible text (computed from the page's HTML and CSS,
    ``stylesheets`` as returned by ``fetch_stylesheets``); pages whose visibility cannot be judged from
    HTML and CSS are returned with ``needs_review=True`` instead of valid. The decision model tells from the
    URL and the evidence lines whether the page offers promotions, a membership or regular prices.
    """
    evidence = _evidence_lines(markdown)
    if not evidence:
        return OfferAssessment(False, "", False, (), ("no_discount_or_price_evidence",))
    visibility = assess_page(markdown, raw_html, facts=(), page_url=page_url, stylesheets=stylesheets)
    reasons: List[str] = []
    needs_review = "no_html" in visibility.reasons
    if needs_review:
        reasons.append("no_html_for_visibility")
    else:
        visible = visibility.visible_text.casefold()
        shown = [e for e in evidence if all(tok in visible for tok in re.findall(r"\d+(?:[.,]\d+)*", e))]
        if not shown:
            return OfferAssessment(False, "", False, tuple(evidence[:3]), ("evidence_not_in_visible_text",))
        evidence = shown
        reasons.extend(sorted(REVIEW_VISIBILITY_REASONS & set(visibility.reasons)))
        needs_review = bool(reasons)
    return OfferAssessment(True, page_offer_kind(page_url, evidence[:6]), needs_review, tuple(evidence[:6]),
                           tuple(reasons))


def _plausible(amount: float) -> bool:
    return MIN_PLAUSIBLE_AMOUNT <= amount <= MAX_PLAUSIBLE_AMOUNT


def _has_amount_off(line: str) -> bool:
    off_match = AMOUNT_OFF_RE.search(line)
    off_digits = re.findall(r"\d+(?:\.\d+)?", off_match.group(0)) if off_match else []
    plausible_off = bool(off_digits) and _plausible(float(off_digits[0]))
    sale_ok = bool(SALE_PRICE_RE.search(line)) and any(_plausible(a) for a in _amounts(line))
    return plausible_off or bool(BOGO_RE.search(line)) or sale_ok


def _line_signal(line: str) -> str:
    """证据行的格式信号：折扣或月费为 "offer"，只有单价为 "unit"，都没有时为空串。"""
    priced = any(_plausible(a) for a in _amounts(line))
    if PERCENT_OFF_RE.search(line) or _has_amount_off(line) or (priced and MONTHLY_RE.search(line)):
        return "offer"
    return "unit" if priced and UNIT_PRICE_RE.search(line) else ""


def _evidence_lines(markdown: str) -> List[str]:
    lines = [ln for ln in (re.sub(r"\s+", " ", ln).strip() for ln in str(markdown or "").splitlines()) if ln]
    signals = [_line_signal(line) for line in lines]
    # 单价行还要指向具体的服务、商品或会员计划；一个页面的单价行一起问
    unit_lines = [line for line, signal in zip(lines, signals) if signal == "unit"]
    tied = dict(zip(unit_lines, name_priced_items(unit_lines)))
    evidence: List[str] = []
    # 同一句话在导航、横幅与正文中重复出现时只差空格、脚注符号或 markdown 转义，按字母数字与 %、$ 去重
    seen_keys: set = set()
    for line, signal in zip(lines, signals):
        if not (signal == "offer" or (signal == "unit" and tied[line])):
            continue
        key = re.sub(r"[^0-9a-z%$]+", "", line.casefold())
        if key not in seen_keys:
            seen_keys.add(key)
            evidence.append(line[:240])
    return evidence


# --- one hop from a promotion / membership hub page --------------------------------------------
HUB_NO_PRICE_REASON = "no_discount_or_price_evidence"
CHROME_TAGS = frozenset({"header", "nav", "footer", "aside", "script", "style", "noscript", "template", "form"})


class _MainLinks(HTMLParser):
    """Collect hrefs from the page body, skipping header, navigation, footer and sidebars."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.depth_in_chrome = 0
        self.links: List[str] = []

    def handle_starttag(self, tag: str, attrs_list) -> None:
        attrs = {k.lower(): (v or "") for k, v in attrs_list}
        if tag in CHROME_TAGS or attrs.get("role", "").lower() in {"navigation", "banner", "contentinfo"}:
            self.depth_in_chrome += 1
            return
        if tag == "a" and not self.depth_in_chrome and attrs.get("href"):
            self.links.append(attrs["href"])

    def handle_endtag(self, tag: str) -> None:
        if tag in CHROME_TAGS and self.depth_in_chrome:
            self.depth_in_chrome -= 1


def is_hub_page(assessment: OfferAssessment, kind_hint: str) -> bool:
    """A promotion or membership page that states no price itself, so the offers must sit one click away."""
    return (not assessment.valid and HUB_NO_PRICE_REASON in assessment.reasons
            and kind_hint in {"promotion", "membership"})


def hub_links(
    raw_html: str,
    hub_url: str,
    *,
    known: Set[str] = frozenset(),
    visited: Set[str] = frozenset(),
    limit: int = 8,
) -> List[str]:
    """Same-site pages linked from a hub's main content that are promotion or membership pages (offers, packages,
    promoted products). Generic collection, treatment and service pages are navigation, not offers."""
    parser = _MainLinks()
    parser.feed(raw_html or "")
    root = registrable_root(_host(canonical_scrape_url(hub_url)))
    hub_canonical = canonical_scrape_url(hub_url)
    all_links = {canonical_scrape_url(urljoin(hub_url, href)) for href in parser.links}
    links: List[str] = []
    for href in parser.links:
        if href.startswith(("mailto:", "tel:", "javascript:", "#")):
            continue
        url = canonical_scrape_url(urljoin(hub_url, href.split("#")[0]))
        if not url or url == hub_canonical or url in links or url in known or url in visited:
            continue
        host = _host(url)
        if not host or registrable_root(host) != root:
            continue
        path = urlparse(url).path or "/"
        if path == "/" or EXCLUDED_PATH_RE.search(path):
            continue
        lang = _LANG_PREFIX.match(path)
        if lang:
            bare = url.replace(f"/{lang.group(1)}/", "/", 1)
            if bare in all_links or bare.rstrip("/") in all_links:
                continue
        links.append(url)
    picked = [url for url, kind in zip(links, url_kinds(links)) if kind in (PROMOTION, MEMBERSHIP)]
    return sorted(picked, key=len)[:limit]


# --- search results as candidates, and offer end dates ------------------------------------------
import datetime as _dt  # noqa: E402

AGGREGATOR_HOSTS = frozenset({
    "groupon.com", "yelp.com", "facebook.com", "instagram.com", "tiktok.com", "twitter.com", "x.com",
    "youtube.com", "pinterest.com", "google.com", "maps.google.com", "linkedin.com", "reddit.com",
    "realself.com", "healthgrades.com", "zocdoc.com", "yellowpages.com", "mapquest.com", "bbb.org", "nextdoor.com",
    "trustpilot.com", "wellnessliving.com", "mindbodyonline.com", "booksy.com", "vagaro.com",
    "fresha.com", "styleseat.com", "podium.com", "weebly.com", "wixsite.com",
})


def is_aggregator(host: str) -> bool:
    root = registrable_root(host)
    return root in AGGREGATOR_HOSTS or host in AGGREGATOR_HOSTS


def search_candidates(
    website: str,
    results: Iterable[Mapping[str, Any]],
    *,
    known: Set[str] = frozenset(),
    allow_blog: bool = False,
    limit: int = 10,
) -> List[Dict[str, str]]:
    """Same-site pages returned by a site-restricted search that are offer pages by URL, or whose title and
    snippet show the clinic's offers or prices."""
    root = registrable_root(_host(canonical_scrape_url(website)))
    hits: Dict[str, Mapping[str, Any]] = {}
    for item in results:
        url = canonical_scrape_url(str(item.get("url") or ""))
        if not url or url in hits or url in known:
            continue
        host = _host(url)
        if not host or registrable_root(host) != root or is_aggregator(host):
            continue
        path = urlparse(url).path or "/"
        if path == "/" or EXCLUDED_PATH_RE.search(path):
            continue
        hits[url] = item
    urls = list(hits)
    kinds = url_kinds(urls)
    # URL 不是 offer 页面（允许文章时包括文章）的结果，看标题与摘要
    unsure = [url for url, kind in zip(urls, kinds) if kind not in OFFER_PAGE_KINDS and (kind != ARTICLE or allow_blog)]
    offering = dict(zip(unsure, search_hits_offer([(url, hits[url].get("title"), hits[url].get("description"))
                                                    for url in unsure])))
    found: List[Dict[str, str]] = []
    for url, kind in zip(urls, kinds):
        if kind in OFFER_PAGE_KINDS or offering.get(url):
            found.append({"url": url, "kind_hint": kind if kind in OFFER_PAGE_KINDS else PROMOTION,
                          "title": str(hits[url].get("title") or "")[:160]})
    return found[:limit]


_MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], start=1)}
END_DATE_RE = re.compile(
    r"(?:valid\s+(?:through|until|thru)|expires?(?:\s+on)?|good\s+(?:through|until)|offer\s+ends?|ends?(?:\s+on)?|"
    r"ending|through|until|thru)\W{0,8}"
    r"((?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\.?\s+\d{1,2}(?:st|nd|rd|th)?(?:,?\s+\d{4})?"
    r"|\d{1,2}/\d{1,2}(?:/\d{2,4})?)", re.I)


def extract_end_dates(text: str, today: Optional[_dt.date] = None) -> List[str]:
    """页面写明的活动结束日期（ISO 格式）。月日没有年份时取当前年份。"""
    today = today or _dt.date.today()
    found: Set[str] = set()
    for match in END_DATE_RE.finditer(str(text or "")):
        raw = match.group(1).lower().replace(".", "")
        try:
            if "/" in raw:
                parts = [int(x) for x in raw.split("/")]
                month, day = parts[0], parts[1]
                year = parts[2] if len(parts) > 2 else None
                if year is not None and year < 100:
                    year += 2000
            else:
                tokens = re.findall(r"[a-z]+|\d+", raw)
                month = _MONTHS[tokens[0][:3]]
                day = int(tokens[1])
                year = int(tokens[2]) if len(tokens) > 2 and len(tokens[2]) == 4 else None
            found.add(_dt.date(year or today.year, month, day).isoformat())
        except (ValueError, KeyError, IndexError):
            continue
    return sorted(found)
