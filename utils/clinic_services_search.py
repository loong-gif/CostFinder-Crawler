"""Firecrawl Search orchestration for clinic_services price discovery."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, List, Sequence
from urllib.parse import urlparse

from utils.clinic_services_botox import website_to_crawl_url
from utils.page_decisions import ARTICLE, MEMBERSHIP, PRICING, PROMOTION, SERVICE, url_kinds

# 常规价目的来源页按网址页面种类打分：促销与会员页的价格不是常规价，文章引用的是市场价格
PAGE_KIND_SCORES = {PROMOTION: -100, MEMBERSHIP: -100, ARTICLE: -40, SERVICE: 30, PRICING: 30}


@dataclass(frozen=True)
class SearchPage:
    url: str
    title: str
    markdown: str


def business_base_domain(website: Any) -> str:
    """Return host for include_domains (full host, not registrable root)."""
    crawl_url = website_to_crawl_url(website)
    if not crawl_url:
        return ""
    host = (urlparse(crawl_url).netloc or "").lower().strip()
    if host.startswith("www."):
        host = host[4:]
    return host


def _normalize_host(url: str) -> str:
    host = (urlparse(url).netloc or "").lower().strip()
    if host.startswith("www."):
        host = host[4:]
    return host


def host_matches_domain(url: str, domain: str) -> bool:
    host = _normalize_host(url)
    domain = domain.lower().strip()
    if not host or not domain:
        return False
    return host == domain or host.endswith("." + domain)


def url_path_scores(urls: Sequence[str]) -> list[int]:
    """一组网址的来源分数；一次交给决策模型。没有网址时没有页面种类，分数为 0。"""
    given = [url for url in urls if url]
    kinds = dict(zip(given, url_kinds(given)))
    return [PAGE_KIND_SCORES.get(kinds[url], 0) if url else 0 for url in urls]


def url_path_score(url: str) -> int:
    return url_path_scores([url])[0]


def search_hit_text(hit: dict[str, Any]) -> str:
    parts = [
        str(hit.get("title") or "").strip(),
        str(hit.get("description") or "").strip(),
        str(hit.get("markdown") or hit.get("content") or "").strip(),
    ]
    return "\n".join(part for part in parts if part)


def pick_service_search_hit(
    hits: Sequence[dict[str, Any]],
    *,
    domain: str,
) -> dict[str, Any] | None:
    """Pick the best menu/pricing page for a domain from Search API hits."""
    ranked: list[tuple[int, int, str, dict[str, Any]]] = []
    hits = [hit for hit in hits if str(hit.get("url") or "").strip()
            and host_matches_domain(str(hit.get("url") or "").strip(), domain)]
    scores = url_path_scores([str(hit["url"]).strip() for hit in hits])
    for hit, score in zip(hits, scores):
        url = str(hit["url"]).strip()
        if score < 0:
            continue
        position_raw = hit.get("position")
        try:
            position = int(position_raw)
        except (TypeError, ValueError):
            position = 999
        ranked.append((score, -position, url, hit))
    if not ranked:
        return None
    ranked.sort(key=lambda item: (item[0], item[1], item[2]), reverse=True)
    return ranked[0][3]


def filter_service_menu_urls(pages: Sequence[SearchPage], *, domain: str) -> List[SearchPage]:
    """Drop promo/blog URLs; prefer pricing/services paths."""
    kept = [p for p in pages if host_matches_domain(p.url, domain)]
    scores = dict(zip((p.url for p in kept), url_path_scores([p.url for p in kept])))
    kept = [p for p in kept if scores[p.url] >= 0]
    kept.sort(key=lambda p: (-scores[p.url], p.url))
    return kept
