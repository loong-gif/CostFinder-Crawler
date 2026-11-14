#!/usr/bin/env python3
"""Turn Firecrawl monitor checks into ``crawl_scheduler.py record`` results for the businesses in ``due.json``.

Reads the checks finished since the last collection (utils/monitor_changes.collect), then for every due business:
``ok`` is true when the latest check of at least one of its pages fetched it, false when every checked page failed;
``changed`` is true when Firecrawl judged a meaningful change on any of its pages after the business's last crawl.
A business none of whose pages has been checked yet (pages enter the crawl monitors on the day they are scheduled)
produces no result and stays due. Writes only ``--out``.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Iterable, Mapping

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from utils.monitor_changes import collect, load  # noqa: E402
from utils.monitor_price_writer_plan import WriterError, normalize_source_url  # noqa: E402


def _key(url: str) -> str | None:
    try:
        return normalize_source_url(url)
    except WriterError:
        return None


def results_from_pages(due_businesses: Iterable[Mapping[str, Any]],
                       pages: Mapping[str, Mapping[str, Any]]) -> list[dict[str, Any]]:
    """pages 为 URL -> utils/monitor_changes 记录的页面状态。监控队列的页面沿用数据库里的写法，
    到期商户的页面是规范化的抓取地址，两边按 normalize_source_url 对上。"""
    by_key = {_key(url): page for url, page in pages.items() if page.get("status")}
    results = []
    for business in due_businesses:
        checked = [by_key[key] for key in {_key(url) for url in business.get("urls", ())} if key in by_key]
        if not checked:
            continue  # 页面还没被 Firecrawl 检查过：留到下次再判定，不算失败
        since = business.get("last_crawled_at")
        changed = any(page.get("last_change") and (since is None or page["last_change"]["finished_at"] > since)
                      for page in checked)
        results.append({"business_id": int(business["business_id"]),
                        "ok": any(page["status"] != "error" for page in checked), "changed": changed})
    return results


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--due", type=Path, required=True, help="due.json from crawl_scheduler.py plan --apply")
    parser.add_argument("--monitor-state-dir", type=Path, default=PROJECT_ROOT / "state",
                        help="state directory holding firecrawl_monitors.json (the monitor host's state/)")
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    counts = collect(args.monitor_state_dir)
    due = json.loads(args.due.read_text(encoding="utf-8"))
    results = results_from_pages(due.get("businesses", []), load(args.monitor_state_dir)["pages"])
    args.out.write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")
    ok = sum(1 for result in results if result["ok"])
    skipped = len(due.get("businesses", [])) - len(results)
    print(f"firecrawl_checks={counts['checks']} businesses={len(results)} ok={ok} failed={len(results) - ok} "
          f"changed={sum(1 for result in results if result['changed'])} not_checked_yet={skipped}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
