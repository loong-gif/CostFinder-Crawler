from __future__ import annotations

import html
import re
import time
from datetime import datetime, timezone
from pathlib import Path

from dateutil.parser import isoparse
from markupsafe import Markup

from scripts.run_data_quality_audit import load_captures
from utils.monitor_price_writer_plan import normalize_source_url
from utils.promo_extraction import traceable
from utils.render_review import AMOUNT_RE, PERCENT_RE, _amount, _joined_amounts, claim_anchors, normalize_anchor

# 页面常把价格写成不带 "$" 的数字（表格单元格 "1,350"）。只认带千位分隔或至少三位整数的独立数字，
# 次数、单位数等小数字以及电话号码、日期里带连字符或斜线的数字段不算金额
BARE_AMOUNT_RE = re.compile(
    r"(?<![\w$.,/-])(?:\d{1,3}(?:,\d{3})+|\d{3,})(?:\.\d{1,2})?(?![\w/-]|[.,]\d|\s?%)")
AMOUNT_FIELDS = ("regular_price", "discount_price", "discount_amount")


class EvidenceIndex:
    """每个来源 URL 最新一次抓取的截图与页面文字；索引缓存 ttl 秒。"""

    def __init__(self, state_dir: Path, ttl: float = 300.0) -> None:
        self.state_dir = Path(state_dir)
        self.ttl = ttl
        # (建立时的 monotonic 时间, 索引)：整体替换，并发请求读到的两者总是一致
        self._cache: tuple[float, dict[str, dict]] | None = None

    def latest(self, url: str) -> dict | None:
        cache = self._cache
        if cache is None or time.monotonic() - cache[0] >= self.ttl:
            cache = self._cache = (time.monotonic(), self._build())
        return cache[1].get(normalize_source_url(url))

    def invalidate(self) -> None:
        self._cache = None

    def _build(self) -> dict[str, dict]:
        # load_captures 已按同一归一键只保留每个来源最新的一次抓取
        return {normalize_source_url(url): {
            "url": url,
            "captured_at": capture["captured_at"],
            "screenshot_path": Path(capture["screenshot_path"]) if capture["screenshot_path"] else None,
            "text": capture["text"],
            "directory": Path(capture["directory"]),
        } for url, capture in load_captures(self.state_dir).items()}


def _aware(value: str | datetime) -> datetime:
    """ISO 字符串或 datetime 统一为带时区的时间；没有时区的按 UTC。"""
    stamp = value if isinstance(value, datetime) else isoparse(value)
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)


def is_stale(capture: dict | None, offer_updated_at: str | datetime) -> bool:
    """没有抓取、没有截图，或抓取早于 offer 最后一次更新。"""
    if capture is None or not capture["screenshot_path"]:
        return True
    return _aware(capture["captured_at"]) < _aware(offer_updated_at)


def _key(anchor: str) -> tuple[str, float]:
    """规范化后的金额或百分比 → (单位, 数值)，"$12.5" 与 "$12.50" 相同。"""
    if anchor.endswith("%"):
        return "%", float(anchor[:-1])
    return "$", _amount(anchor)


def _offer_anchors(offer: dict) -> list[str]:
    """offer 原文里的金额与百分比，加上价格字段与各 item 单价。"""
    anchors = claim_anchors(_joined_amounts(offer["offer_raw_text"] or ""))
    amounts = [offer[name] for name in AMOUNT_FIELDS] + [item["unit_price"] for item in offer["items"]]
    anchors += [normalize_anchor(f"${float(value):.2f}") for value in amounts if value is not None]
    if offer["discount_percent"] is not None:
        anchors.append(normalize_anchor(f"{float(offer['discount_percent']):g}%"))
    return anchors


def _occurrences(text: str):
    """页面文字里每处金额与百分比的 (起点, 终点, 键)。"""
    for pattern in (AMOUNT_RE, PERCENT_RE):
        for match in pattern.finditer(text):
            # 金额后面的标点逗号不属于金额
            token = match.group(0).rstrip(",")
            yield match.start(), match.start() + len(token), _key(normalize_anchor(token))
    for match in BARE_AMOUNT_RE.finditer(text):
        yield match.start(), match.end(), _key(normalize_anchor("$" + match.group(0)))


def highlight(text: str, offer: dict) -> dict:
    """页面文字中标出 offer 的金额与百分比，并逐行判定 offer 原文能否在页面上追溯。

    返回 {"html": Markup, "amounts": [{"value", "found"}], "lines": [{"line", "traceable"}]}。
    html 里拆在几行的同一个金额合并显示，其余换行原样保留（模板用 pre-wrap 显示）。
    """
    page = _joined_amounts(text)
    wanted: dict[tuple[str, float], str] = {}
    for anchor in _offer_anchors(offer):
        wanted.setdefault(_key(anchor), anchor)
    spans = sorted(span for span in _occurrences(page) if span[2] in wanted)
    parts, position = [], 0
    for start, end, _ in spans:
        if start < position:
            continue
        parts += [html.escape(page[position:start]), '<mark class="hit">', html.escape(page[start:end]), "</mark>"]
        position = end
    parts.append(html.escape(page[position:]))
    found = {key for _, _, key in spans}
    lines = [line.strip() for line in (offer["offer_raw_text"] or "").splitlines() if line.strip()]
    return {"html": Markup("".join(parts)),
            "amounts": [{"value": value, "found": key in found} for key, value in wanted.items()],
            "lines": [{"line": line, "traceable": traceable(line, text)} for line in lines]}
