"""测试用：写入 utils/monitor_changes 的状态文件，表示 Firecrawl 监控已判定这些页面有变化。"""
from __future__ import annotations

from pathlib import Path

from utils.monitor_changes import STATE_FILE
from utils.monitor_price_store import atomic_json


def firecrawl_changes(root: Path, bucket: str, urls: list[str], *, changed: list[str] | None = None,
                      check_id: str = "check-1") -> None:
    """桶 bucket 的页面为 urls；changed（默认全部）是 Firecrawl 判定有意义变化、尚未处理的页面。"""
    changed = urls if changed is None else changed
    pages = {url: {"status": "changed" if url in changed else "same", "checked_at": "2026-11-15T06:01:00+00:00",
                   **({"last_change": {"check_id": check_id, "monitor_id": "m1",
                                       "finished_at": "2026-11-15T06:01:00+00:00"}} if url in changed else {})}
             for url in urls}
    atomic_json(Path(root) / STATE_FILE, {"collected_through": {}, "pages": pages, "buckets": {
        bucket: {"monitor_id": "m1", "kind": "promotion", "urls": urls}}})
