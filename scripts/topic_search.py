# --out-dir 的输出：
#   hits.json             每条搜索命中（query, url, title, description）
#   lookups.json          未匹配站点在 Google Maps 找到的地点（"<site> <lookup city>, <state>"）
#   register_places.json  已匹配的地点，即 register-businesses 的 --input
#   seeds.json            每个站点的网站与疑似促销命中页，供 discover-pages --seeds 使用
#   report.json           搜索精度（诊所命中率、区域外与未匹配站点）
# 没有匹配地点的站点会在 Google Maps 查询后再次匹配，直到没有未查询的站点。
# 用同一 --out-dir 再次运行时复用 hits.json 与 lookups.json，已完成的搜索与查询不重复。对数据库只读。
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from utils.topic_search_run import add_topic_arguments, search_topic, topic_from_args  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description="Discover promotion pages by topic search in a city (self-hosted Firecrawl /v1/search)")
    add_topic_arguments(parser)
    parser.add_argument("--places", action="append", type=Path, required=True,
                        help="discover-businesses output, repeatable")
    parser.add_argument("--out-dir", type=Path)
    args = parser.parse_args()

    out_dir = args.out_dir or PROJECT_ROOT / "output/pipeline/topic_search" / datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    places = [place for path in args.places for place in json.loads(path.read_text())]
    result = search_topic(out_dir, topic_from_args(args), places)
    print(json.dumps({**result["report"], "out_dir": str(out_dir)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
