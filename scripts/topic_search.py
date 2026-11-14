"""Discover promotion pages by topic search in a city (self-hosted Firecrawl /v1/search).

Runs every --query template for every --area, keeps hits whose site belongs to a Google Maps place in one
of the --city values, and writes to --out-dir:
  hits.json             every search hit (query, url, title, description)
  lookups.json          Google Maps places found per unmatched site ("<site> <lookup city>, <state>")
  register_places.json  matched places: the --input of register-businesses
  seeds.json            per site: website and promotion-like hit pages, for discover-pages --seeds
  report.json           search precision (clinic hit rate, out-of-area and unmatched sites)
Sites without a matching place are looked up in Google Maps and matched again until no site is left
unlooked-up. Running again with the same --out-dir reuses hits.json and lookups.json, so finished searches
and lookups are not repeated. Read-only against the database.
`scheduled-discovery topic` runs the same search as a scheduled batch through registration, pages, offers and
service links.
"""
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
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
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
