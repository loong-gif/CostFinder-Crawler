# out_dir 中的文件：
#   hits.json             全部搜索命中（query、url、title、description）
#   lookups.json          没对上诊所的站点在 Google Maps 补查到的地点（"<域名主体> <补查城市>, <州>"）
#   register_places.json  对上目标城市诊所的地点：register-businesses 的输入
#   seeds.json            每个站点的网站与促销类命中页：discover-pages --seeds 的输入
#   report.json           搜索精度（诊所命中率、外地与未匹配站点）
# 同一 out_dir 再次运行时复用 hits.json 与 lookups.json，不重复搜索与补查。
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
from typing import Any, Dict, List, Mapping

from dotenv import load_dotenv

from utils.area_discovery import add_area_arguments, area_from_args
from utils.gmaps_scraper_client import GMAPS_SCRAPER_URL, GmapsClient
from utils.page_discovery_run import Firecrawl
from utils.pipeline_run import PROJECT_ROOT
from utils.service_endpoints import FIRECRAWL_URL
from utils.topic_search import (DEFAULT_QUERY_TEMPLATES, expand_queries, lookup_keyword, match_with_lookups,
                                run_topic_search, search_report)

LOOKUP_WAIT_S = 150  # 单关键词补查任务：scraper 偶尔抓完不结束任务，不等满 max_time


def add_topic_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--area", action="append",
                        help="search area, repeatable; only for query templates that contain {area}")
    parser.add_argument("--city", action="append",
                        help="Google Maps city a matched place must be in, repeatable; without it any city counts")
    parser.add_argument("--state", help="two-letter state code of --city (for Google Maps discovery and lookups)")
    parser.add_argument("--lookup-city", help="city in lookup keywords (default: the first --city)")
    parser.add_argument("--query", action="append",
                        help=f"query template, repeatable (default {list(DEFAULT_QUERY_TEMPLATES)})")
    parser.add_argument("--limit", type=int, default=100, help="results per query (100 is what the search returns at most)")
    parser.add_argument("--interval", type=float, default=4.0, help="minimum seconds between queries")
    add_area_arguments(parser)


def topic_from_args(args: argparse.Namespace) -> Dict[str, Any]:
    cities = args.city or []
    if cities and not args.state:
        raise SystemExit("--city needs --state")
    lookup_city = args.lookup_city or (cities[0] if cities else None)
    # 坐标区域按距离匹配，替代 --city 名单；区域名用作补查关键词里的城市（--lookup-city）
    area = area_from_args(args, lookup_city, args.state)
    if area is not None and cities:
        raise SystemExit("--center replaces --city: give the area name with --lookup-city")
    return {"areas": args.area or [], "cities": cities, "state": args.state, "lookup_city": lookup_city,
            "queries": args.query or list(DEFAULT_QUERY_TEMPLATES), "limit": args.limit, "interval": args.interval,
            "area": area}


def search_topic(out_dir: Path, topic: Mapping[str, Any], places: List[Dict[str, Any]]) -> Dict[str, Any]:
    """搜索 topic 的全部查询，命中按网站归到 places 与补查到的诊所；返回精度报告、待注册地点与种子页面。"""
    load_dotenv(PROJECT_ROOT / ".env")
    out_dir.mkdir(parents=True, exist_ok=True)
    hits_path, lookups_path = out_dir / "hits.json", out_dir / "lookups.json"
    if hits_path.exists():
        hits = json.loads(hits_path.read_text())
    else:
        firecrawl = Firecrawl(FIRECRAWL_URL, os.getenv("FIRECRAWL_SELF_HOSTED_API_KEY", ""))
        queries = expand_queries(topic["queries"], topic["areas"])
        hits = run_topic_search(firecrawl.search, queries, limit=topic["limit"], interval=topic["interval"])
        hits_path.write_text(json.dumps(hits, indent=1, ensure_ascii=False))
    done = json.loads(lookups_path.read_text()) if lookups_path.exists() else {}
    proxies = [p.strip() for p in os.getenv("GMAPS_SCRAPER_PROXIES", "").split(",") if p.strip()]
    client = GmapsClient(GMAPS_SCRAPER_URL, proxies=proxies)

    def lookup(root: str) -> List[Dict[str, Any]]:
        return client.discover(f"costfinder-lookup-{root}", [lookup_keyword(root, topic["lookup_city"], topic["state"])],
                               depth=1, max_time=900, wait_timeout=LOOKUP_WAIT_S)

    def save(lookups: Dict[str, List[Dict[str, Any]]]) -> None:
        lookups_path.write_text(json.dumps(lookups, indent=1, ensure_ascii=False))

    matched, _, lookups = match_with_lookups(hits, places, topic["cities"], lookup, done=done, save=save,
                                             area=topic.get("area"))
    report = {**search_report(hits, matched), "lookups": len(lookups)}
    register = list({p["google_place_id"]: p for c in matched["clinics"] for p in c["places"]}.values())
    seeds = {c["root"]: {"website": c["website"], "candidates": c["candidates"]} for c in matched["clinics"]}
    (out_dir / "register_places.json").write_text(json.dumps(register, indent=1, ensure_ascii=False))
    (out_dir / "seeds.json").write_text(json.dumps(seeds, indent=1, ensure_ascii=False))
    (out_dir / "report.json").write_text(json.dumps({**report, "matched": matched}, indent=1, ensure_ascii=False))
    return {"report": report, "register": register, "seeds": seeds}
