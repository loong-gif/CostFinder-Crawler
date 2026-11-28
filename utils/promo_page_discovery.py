# 从站点地图找新的促销 / 会员页面，只保留有真实价格证据的页面。
# 候选页面的种类按 URL 路径整词判定（促销 / 会员 / 价目）；页面有没有促销每页问一次决策模型（整页 markdown 一个问题）。
# 证据行、价格与日期的格式、可见性检查是确定性的。
from __future__ import annotations

import datetime as _dt
import re
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Mapping, Optional, Set, Tuple
from html.parser import HTMLParser
from urllib.parse import urljoin, urlparse

from utils import promotion_rules
from utils.crawler_visibility import CSS_UNCERTAIN_REASONS, assess_page
from utils.crawler_visibility_sheets import Stylesheet
from utils.firecrawl_scrape_raw_db import canonical_scrape_url
from utils.promo_paths import normalized_host
from utils.price_decisions import holds, promotion_text_question

PROMOTION, MEMBERSHIP, PRICING = "promotion", "membership", "pricing"
# 候选页面的 URL 路径词典（整词或词首；black-friday 等相邻两词连写后再比较）
PROMO_PREFIXES = ("special", "promo", "offer", "deal", "discount", "coupon", "saving", "sale", "bundle", "package",
                  "reward", "loyalty", "blackfriday", "cybermonday", "holiday", "seasonal", "vip", "giftwith")
PROMO_TOKENS = frozenset({"event", "events", "summer", "fall", "winter", "spring", "sale", "bogo", "free"})
MEMBERSHIP_PREFIXES = ("member", "subscription", "beautybank", "botoxbank", "toxbank")
MEMBERSHIP_TOKENS = frozenset({"club", "vip"})
PRICING_TOKENS = frozenset({"price", "prices", "pricing", "rate", "rates", "cost", "costs", "menu", "fees", "fee"})
# specialty、specialist 不是 special
_NOT_PROMO_WORD = re.compile(r"^special(?:t|i)")
BLOG_PATH_RE = re.compile(r"/(blog|news|articles?|press|journal|post|posts)(/|$)", re.I)

# 不是内容页的路径：站点结构、账户与购物流程、条款与政策、静态文件
EXCLUDED_PATH_RE = re.compile(
    r"/(tag|category|author|feed|wp-content|wp-json|cart|checkout|account|login|privacy|terms|careers?|jobs?|"
    r"sitemap|cdn-cgi|rsvp|registration|[a-z-]*terms[a-z-]*|conditions|policy|policies)(/|$)|"
    r"(?:rsvp|registration|terms-and-conditions)[a-z-]*$|\.(pdf|jpe?g|png|gif|webp|svg|css|js|xml|zip|mp4)$", re.I)

AMOUNT_RE = re.compile(r"\$\s?\d{1,3}(?:,\d{3})*(?:\.\d{2})?|\b\d{1,5}(?:\.\d{2})?\s?(?:usd|dollars)\b", re.I)
PERCENT_RE = re.compile(r"\b\d{1,2}(?:\.\d+)?\s?%", re.I)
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


_LANG_PREFIX = re.compile(r"^/([a-z]{2}(?:-[a-z]{2})?)/", re.I)


def _promo_word(word: str) -> bool:
    return word.startswith(PROMO_PREFIXES) and not _NOT_PROMO_WORD.match(word)


def path_kind(path: str) -> str:
    """URL 路径按整词判定页面种类（promotion / membership / pricing），都不是时为空串；"ideal" 不会命中 "deal"。"""
    tokens = [t for t in re.split(r"[^a-z0-9]+", path.lower()) if t]
    words = tokens + [a + b for a, b in zip(tokens, tokens[1:])]  # black-friday -> blackfriday
    if any(w.startswith(MEMBERSHIP_PREFIXES) for w in words) or MEMBERSHIP_TOKENS & set(tokens):
        return MEMBERSHIP
    if any(_promo_word(w) for w in words) or PROMO_TOKENS & set(tokens):
        return PROMOTION
    if PRICING_TOKENS & set(tokens):
        return PRICING
    return ""


def candidate_urls(
    website: str,
    mapped: Iterable[str],
    *,
    known: Set[str] = frozenset(),
    allow_blog: bool = False,
    limit: int = 10,
) -> List[Dict[str, str]]:
    """Same-site URLs that look like a promotion, membership or price page and that are new to us."""
    root = registrable_root(normalized_host(canonical_scrape_url(website)))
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
        host = normalized_host(url)
        if not host or registrable_root(host) != root:
            continue
        path = urlparse(url).path or "/"
        if path == "/" or EXCLUDED_PATH_RE.search(path) or (BLOG_PATH_RE.search(path) and not allow_blog):
            continue
        urls.append(url)
    found = [{"url": url, "kind_hint": kind} for url in urls if (kind := path_kind(urlparse(url).path or "/"))]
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
                      stylesheets: Mapping[str, Stylesheet], kind_hint: str) -> OfferAssessment:
    """页面有效：决策模型判定页面的可见文字写了促销（每页问一次）；会员页写了月费、价目页写了单价也算。
    kind_hint 是 URL 路径判定的页面种类。

    可见文字按 HTML 与 CSS 计算（``stylesheets`` 来自 ``fetch_stylesheets``），隐藏的折扣不算；证据行（带金额或
    百分比的行）只保留数字出现在可见文字中的行。没有 HTML、或 HTML 与 CSS 判定不了可见性的页面标为待复核。
    """
    lines = _lines(markdown)
    if not lines:
        return OfferAssessment(False, "", False, (), (HUB_NO_PRICE_REASON,))
    evidence = _evidence_lines(lines)
    visibility = assess_page(markdown, raw_html, facts=(), page_url=page_url, stylesheets=stylesheets,
                             classify_images=False)
    reasons: List[str] = []
    if "no_html" in visibility.reasons:
        reasons.append("no_html_for_visibility")
        text, shown = "\n".join(lines), evidence
    else:
        visible = visibility.visible_text.casefold()
        text = visibility.visible_text
        shown = [e for e in evidence if all(tok in visible for tok in re.findall(r"\d+(?:[.,]\d+)*", e))]
        reasons.extend(sorted(REVIEW_VISIBILITY_REASONS & set(visibility.reasons)))
    # 每个页面问一次：页面的可见文字（没有 HTML 时整页 markdown）作为一个问题
    promotion = holds([promotion_text_question(text)])[0]
    membership = kind_hint == MEMBERSHIP and any(MONTHLY_RE.search(line) for line in shown)
    pricing = kind_hint == PRICING and any(UNIT_PRICE_RE.search(line) for line in shown)
    if not (promotion or membership or pricing):
        if not evidence:
            reason = HUB_NO_PRICE_REASON
        else:
            reason = "no_promotion_stated" if shown else "evidence_not_in_visible_text"
        return OfferAssessment(False, "", False, tuple(evidence[:3]), (reason,))
    kind = kind_hint or PROMOTION
    if not evidence:
        # 促销没有写金额或百分比（买赠）：证据数字核对不了，交给渲染核验；页面也按中心页沿链接再找一层
        return OfferAssessment(True, kind, True, (), (HUB_NO_PRICE_REASON, *reasons))
    if not shown:
        return OfferAssessment(False, "", False, tuple(evidence[:3]), ("evidence_not_in_visible_text",))
    return OfferAssessment(True, kind, bool(reasons), tuple(shown[:6]), tuple(reasons))


def _plausible(amount: float) -> bool:
    return MIN_PLAUSIBLE_AMOUNT <= amount <= MAX_PLAUSIBLE_AMOUNT


def _lines(markdown: str) -> List[str]:
    return [ln for ln in (re.sub(r"\s+", " ", ln).strip() for ln in str(markdown or "").splitlines()) if ln]


def _evidence_lines(lines: List[str]) -> List[str]:
    """写了合理金额或百分比的行（格式判断）。"""
    evidence: List[str] = []
    # 同一句话在导航、横幅与正文中重复出现时只差空格、脚注符号或 markdown 转义，按字母数字与 %、$ 去重
    seen_keys: set = set()
    for line in lines:
        if not (any(_plausible(amount) for amount in _amounts(line)) or PERCENT_RE.search(line)):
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
    """促销或会员页本身没写任何金额：优惠可能在下一层页面。"""
    return HUB_NO_PRICE_REASON in assessment.reasons and kind_hint in {PROMOTION, MEMBERSHIP}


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
    root = registrable_root(normalized_host(canonical_scrape_url(hub_url)))
    hub_canonical = canonical_scrape_url(hub_url)
    all_links = {canonical_scrape_url(urljoin(hub_url, href)) for href in parser.links}
    links: List[str] = []
    for href in parser.links:
        if href.startswith(("mailto:", "tel:", "javascript:", "#")):
            continue
        url = canonical_scrape_url(urljoin(hub_url, href.split("#")[0]))
        if not url or url == hub_canonical or url in links or url in known or url in visited:
            continue
        host = normalized_host(url)
        if not host or registrable_root(host) != root:
            continue
        path = urlparse(url).path or "/"
        if path == "/" or EXCLUDED_PATH_RE.search(path) or BLOG_PATH_RE.search(path):
            continue
        lang = _LANG_PREFIX.match(path)
        if lang:
            bare = url.replace(f"/{lang.group(1)}/", "/", 1)
            if bare in all_links or bare.rstrip("/") in all_links:
                continue
        if path_kind(path) in (PROMOTION, MEMBERSHIP):
            links.append(url)
    return sorted(links, key=len)[:limit]


# --- search results as candidates, and offer end dates ------------------------------------------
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
    """站内搜索返回的同站页面（不含聚合站、站点结构页与默认不含的博客）。搜索词本身限定了促销、会员与价格，
    页面有没有促销在抓取后判定；种类按 URL 路径判定，判定不了时按促销页处理。"""
    root = registrable_root(normalized_host(canonical_scrape_url(website)))
    found: List[Dict[str, str]] = []
    seen: Set[str] = set()
    for item in results:
        url = canonical_scrape_url(str(item.get("url") or ""))
        if not url or url in seen or url in known:
            continue
        host = normalized_host(url)
        if not host or registrable_root(host) != root or is_aggregator(host):
            continue
        path = urlparse(url).path or "/"
        if path == "/" or EXCLUDED_PATH_RE.search(path) or (BLOG_PATH_RE.search(path) and not allow_blog):
            continue
        seen.add(url)
        found.append({"url": url, "kind_hint": path_kind(path) or PROMOTION,
                      "title": str(item.get("title") or "")[:160]})
    return found[:limit]


END_DATE_RE = re.compile(
    r"(?:valid\s+(?:through|until|thru)|expires?(?:\s+on)?|good\s+(?:through|until)|offer\s+ends?|ends?(?:\s+on)?|"
    r"ending|through|until|thru)\W{0,8}"
    r"((?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\.?\s+\d{1,2}(?:st|nd|rd|th)?(?:,?\s+\d{4})?"
    r"|\d{1,2}/\d{1,2}(?:/\d{2,4})?)", re.I)


def extract_end_dates(text: str, today: Optional[_dt.date] = None) -> List[str]:
    """页面写明的活动结束日期（ISO 格式）。月日没有年份时取当前年份。"""
    today = today or promotion_rules.today()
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
                month = promotion_rules.MONTHS[tokens[0][:3]]
                day = int(tokens[1])
                year = int(tokens[2]) if len(tokens) > 2 and len(tokens[2]) == 4 else None
            found.add(_dt.date(year or today.year, month, day).isoformat())
        except (ValueError, KeyError, IndexError):
            continue
    return sorted(found)
