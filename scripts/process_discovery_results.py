# 输入项字段：google_place_id, name, address, city, review_count, score, category, website。
# apply.sql 是单个 DO 块，其语句跳过已登记的地点，同一批地点重复运行不会重复登记；经 Supabase MCP 执行，
# 下一次 crawl-schedule plan 把新商家加入抓取排期。网站匹配多个现有商家且街道地址无法区分的地点写入
# ambiguous.json，下次发现时重新判定。现有商家不会被删除或降级。
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from utils.discovery_register import read_master, register_places  # noqa: E402

OUTPUT_DIR = PROJECT_ROOT / "output" / "pipeline" / "register_businesses"


def main() -> int:
    parser = argparse.ArgumentParser(description="Register discovered places (JSON list) in the catalogue and crawl state, rendering apply.sql")
    parser.add_argument("--input", required=True, help="JSON file with discovered places")
    parser.add_argument("--city", help="city name this run covered (updates its discovery timestamps)")
    parser.add_argument("--state", default="", help="state code for --city")
    parser.add_argument("--snapshot", type=Path, help="snapshot.json of master_business_info; default: read it now")
    args = parser.parse_args()
    now = datetime.now(timezone.utc)
    run_dir = OUTPUT_DIR / now.strftime("%Y%m%dT%H%M%SZ")
    places = json.loads(Path(args.input).read_text(encoding="utf-8"))
    print(register_places(places, read_master(run_dir, args.snapshot), city=args.city, state=args.state,
                          now=now, run_dir=run_dir))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
