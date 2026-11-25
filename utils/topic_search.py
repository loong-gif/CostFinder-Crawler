# 搜索结果里混着百科、点评、团购、厂商站点和外地诊所。只有网站域名与目标区域某家诊所（Google Maps 结果）一致的命中才保留，
# 其余按「没有对应诊所」统计；同一域名可以对应多家分店，每家分店都注册。
from __future__ import annotations

import time
from collections import defaultdict
from typing import Any, Callable, Iterable, Mapping
from urllib.parse import urlsplit

from utils.area_discovery import in_area
from utils.discovery_search import SearchHealth
from utils.firecrawl_scrape_raw_db import canonical_scrape_url
from utils.promo_page_discovery import is_aggregator, registrable_root, search_candidates

# 默认查询不带地区：只搜 botox 价格与促销，命中按网站归到目标城市的诊所（模板里写 {area} 时按 --area 展开）
DEFAULT_QUERY_TEMPLATES = ("botox price", "botox specials", "botox promotion")


class SearchUnavailable(RuntimeError):
    pass
# Google Maps 类别明显不是医美诊所的地点：同域名的命中不算诊所（例如普拉提馆、理发店、公司总部）
NON_CLINIC_CATEGORIES = frozenset({
    "physical fitness program", "gym", "yoga studio", "pilates studio", "hair salon", "barber shop", "nail salon",
    "corporate office", "software company", "marketing agency", "internet marketing service", "pharmacy",
    "federal government office", "government office", "hospital", "medical center", "dentist", "dental clinic",
})


def expand_queries(templates: Iterable[str], areas: Iterable[str]) -> list[str]:
    templates, areas = list(templates), list(areas)
    if not areas:
        with_area = [template for template in templates if "{area}" in template]
        if with_area:
            raise ValueError(f"query templates need --area: {with_area}")
        return templates
    return list(dict.fromkeys(template.format(area=area) for area in areas for template in templates))


def site_root(url: str) -> str:
    host = urlsplit(url if "://" in url else "https://" + url).hostname or ""
    return registrable_root(host.lower())


def run_topic_search(search: Callable[[str, int], list[Mapping[str, Any]]], queries: Iterable[str], *,
                     limit: int, interval: float) -> list[dict[str, str]]:
    """逐条查询；interval 是两次查询之间的最短间隔（自托管搜索的上游引擎会限制连续请求）。

    搜索服务不可用时自托管 Firecrawl 只返回空结果和一条 warning：某条查询没有结果时用探测查询区分，
    探测查询也没有结果即抛出 SearchUnavailable，不把服务故障当作没有命中。"""
    hits: list[dict[str, str]] = []
    for index, query in enumerate(queries):
        if index:
            time.sleep(interval)
        rows = search(query, limit)
        if not rows:
            time.sleep(interval)
            if not search(SearchHealth.CANARY, 5):
                raise SearchUnavailable(f"search backend returned nothing for {query!r} and the canary query")
        for row in rows:
            url = canonical_scrape_url(str(row.get("url") or ""))
            if url:
                hits.append({"query": query, "url": url, "title": str(row.get("title") or ""),
                             "description": str(row.get("description") or "")})
    return hits


def site_host(url: str) -> str:
    host = (urlsplit(url if "://" in url else "https://" + url).hostname or "").lower()
    return host[4:] if host.startswith("www.") else host


def owned_hits(place: Mapping[str, Any], root: str, hits: list[Mapping[str, str]]) -> list[Mapping[str, str]]:
    """地点网站是整个域名（例如 carriespilatesplus.com）时，域名下所有子域名的命中都属于它；
    网站在子域名上（例如 dss.glossgenius.com，预约平台上的一家店）时只认同一子域名的命中，
    平台自己的页面（glossgenius.com/blog）不能归到平台上的商家。"""
    host = site_host(str(place["website"]))
    return [hit for hit in hits if host == root or host == site_host(hit["url"])]


def _local(place: Mapping[str, Any], wanted: set[str], area: Mapping[str, Any] | None) -> bool:
    """地点是否在目标区域：给了坐标区域时按与中心的距离判定；否则按城市，没有目标城市时任何城市的诊所都算，
    没有城市的地点无法核对页面城市，不登记。"""
    if area is not None:
        return in_area(area, place)
    city = str(place.get("city") or "").strip()
    return city.casefold() in wanted if wanted else bool(city)


def match_hits(hits: list[Mapping[str, str]], places: list[Mapping[str, Any]],
               cities: Iterable[str], area: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """命中按网站域名归到目标区域的诊所；返回 clinics（含候选页面）、out_of_area 与 unmatched 三类。"""
    wanted = {city.casefold() for city in cities}
    places_by_root: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for place in places:
        if (str(place.get("website") or "").strip()
                and str(place.get("category") or "").casefold() not in NON_CLINIC_CATEGORIES):
            places_by_root[site_root(str(place["website"]))].append(place)
    hits_by_root: dict[str, list[Mapping[str, str]]] = defaultdict(list)
    for hit in hits:
        root = site_root(hit["url"])
        if root and not is_aggregator(root):
            hits_by_root[root].append(hit)
    clinics, out_of_area, unmatched = [], [], []
    for root, root_hits in sorted(hits_by_root.items()):
        owners = [(place, owned) for place in places_by_root.get(root, [])
                  if (owned := owned_hits(place, root, root_hits))]
        local = [(place, owned) for place, owned in owners if _local(place, wanted, area)]
        if local:
            website = str(local[0][0]["website"])
            local_hits = list({hit["url"]: hit for _, owned in local for hit in owned}.values())
            candidates = search_candidates(website, local_hits, limit=50)
            queries = {hit["url"]: hit["query"] for hit in local_hits}
            clinics.append({"root": root, "website": website, "places": [place for place, _ in local],
                            "hits": local_hits,
                            "candidates": [{**c, "query": queries.get(c["url"], "")} for c in candidates]})
        elif owners:
            out_of_area.append({"root": root, "cities": sorted({str(place.get("city")) for place, _ in owners}),
                                "hits": root_hits})
        else:
            unmatched.append({"root": root, "hits": root_hits})
    return {"clinics": clinics, "out_of_area": out_of_area, "unmatched": unmatched}


def lookup_keyword(root: str, city: str | None, state: str | None) -> str:
    """Google Maps 补查关键词：网站域名主体加城市与州；不限城市时只用域名主体。"""
    name = root.split(".")[0]
    return f"{name} {city}, {state}" if city else name


def match_with_lookups(hits: list[Mapping[str, str]], places: list[Mapping[str, Any]], cities: Iterable[str],
                       lookup: Callable[[str], list[dict[str, Any]]], *, done: Mapping[str, list[dict[str, Any]]],
                       save: Callable[[dict[str, list[dict[str, Any]]]], None], area: Mapping[str, Any] | None = None
                       ) -> tuple[dict[str, Any], list[Mapping[str, Any]], dict[str, list[dict[str, Any]]]]:
    """匹配命中；没有对应诊所的站点逐个在 Google Maps 补查，补查到的地点加入后重新匹配，直至没有未查过的站点。
    done 是早先的补查结果（不再重复查询），每查完一个站点调用 save 保存全部补查结果。
    返回 (匹配结果, 全部地点, 全部补查结果)。"""
    lookups = dict(done)
    while True:
        everything = list({str(p["google_place_id"]): p for p in
                           [*places, *(p for found in lookups.values() for p in found)]}.values())
        matched = match_hits(hits, everything, cities, area)
        pending = [site["root"] for site in matched["unmatched"] if site["root"] not in lookups]
        if not pending:
            return matched, everything, lookups
        for root in pending:
            lookups[root] = lookup(root)
            save(dict(lookups))


def search_report(hits: list[Mapping[str, str]], matched: Mapping[str, Any]) -> dict[str, Any]:
    """搜索发现的精度：命中里有多少落在目标区域的诊所网站上，其中多少本身就是促销类页面。"""
    clinic_hits = sum(len(c["hits"]) for c in matched["clinics"])
    return {
        "hits": len(hits),
        "sites": len(matched["clinics"]) + len(matched["out_of_area"]) + len(matched["unmatched"]),
        "clinic_sites": len(matched["clinics"]),
        "clinic_places": sum(len(c["places"]) for c in matched["clinics"]),
        "clinic_hits": clinic_hits,
        "clinic_hit_rate": round(clinic_hits / len(hits), 3) if hits else 0.0,
        "promotion_page_candidates": sum(len(c["candidates"]) for c in matched["clinics"]),
        "out_of_area_sites": [c["root"] for c in matched["out_of_area"]],
        "unmatched_sites": len(matched["unmatched"]),
    }
