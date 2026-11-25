# 页面发现时 Firecrawl 抓到的页面按 URL 存在批次的 pages/scrapes/。请求与页面抽取相同（正文 markdown，另带 rawHtml
# 供可见性判断），抓取阶段直接用这份结果补条款页、横幅与 OCR，不再请求 Firecrawl。
# 原始记录沿用这里的抓取时间：页面抽取按它核对 24 小时证据时长。
from __future__ import annotations

import hashlib
import json
import os
import threading
from datetime import datetime
from pathlib import Path
from typing import Any

from utils.pipeline_db import EVIDENCE_MAX_AGE

SCRAPE_FORMATS = ("markdown", "rawHtml")
ONLY_MAIN_CONTENT = True
# 抓取之后还有可见性渲染、页面抽取与待执行 SQL 的排队：只复用不超过证据时长一半的结果。
# 证据过期退回抓取阶段时，旧结果已超过证据时长，不会再被复用
REUSE_MAX_AGE = EVIDENCE_MAX_AGE / 2


def scrapes_dir(pages_batch: Path) -> Path:
    return Path(pages_batch) / "scrapes"


def _path(directory: Path, url: str) -> Path:
    return directory / (hashlib.sha256(url.encode()).hexdigest()[:32] + ".json")


def save_scrape(directory: Path, url: str, data: dict[str, Any], captured_at: datetime) -> None:
    if captured_at.tzinfo is None:
        raise ValueError("captured_at without timezone")
    directory.mkdir(parents=True, exist_ok=True)
    target = _path(directory, url)
    staging = target.with_name(f".{target.name}.{os.getpid()}.{threading.get_ident()}.new")
    staging.write_text(json.dumps({"url": url, "captured_at": captured_at.isoformat(), "data": data},
                                  ensure_ascii=False), encoding="utf-8")
    os.replace(staging, target)


def reusable_scrape(directory: Path, url: str, now: datetime) -> tuple[dict[str, Any], datetime] | None:
    """页面发现时抓到且未超过 REUSE_MAX_AGE 的结果与抓取时间；没有或已过时返回 None。"""
    target = _path(directory, url)
    if not target.exists():
        return None
    record = json.loads(target.read_text(encoding="utf-8"))
    captured_at = datetime.fromisoformat(record["captured_at"])
    if now - captured_at > REUSE_MAX_AGE:
        return None
    return record["data"], captured_at
