# offer 原文是否是页面上的引用：逐字（规范化后）出现，或按行、表格单元拆开的各段都出现；
# 页面在原文中间夹着的按钮文字（Book Now、View Offer Details）不算断开。
from __future__ import annotations

import re

from utils.offer_conditions import _normalize_text

# 页面上的按钮与链接文字（规范化后的整段文字）：核对原文是否连续时不算页面内容
UI_ACTION_PHRASES = frozenset({
    "book now", "book here", "book online", "book today", "book an appointment", "book appointment",
    "book a consultation", "learn more", "read more", "view details", "view offer", "view offer details",
    "view product details", "see details", "see offer", "get offer", "get offer now", "claim offer", "claim now",
    "redeem now", "redeem offer", "shop now", "buy now", "add to cart", "call now", "schedule now",
    "schedule an appointment", "request an appointment", "click here", "more info", "get coupon"})
_UI_ACTION_RE = re.compile(
    "(?<= )(?:" + "|".join(re.escape(p) for p in sorted(UI_ACTION_PHRASES, key=len, reverse=True)) + ")(?= )")


def _without_ui_actions(text: str) -> str:
    """去掉按钮与链接文字后的规范化文本：独占一行的按钮文字、紧跟在按钮行后以 "for " 开头的按钮说明
    （"View Offer Details" / "for the New Patient Offer"），以及行内的按钮文字。"""
    kept: list[str] = []
    after_action = False
    for line in str(text or "").splitlines():
        key = _normalize_text(line)
        if key in UI_ACTION_PHRASES or (after_action and key.startswith("for ")):
            after_action = key in UI_ACTION_PHRASES
            continue
        after_action = False
        kept.append(line)
    joined = f" {_normalize_text(chr(10).join(kept))} "
    joined = _UI_ACTION_RE.sub(" ", joined)
    return " ".join(joined.split())


def raw_text_supported(raw_text: str, evidence: str) -> bool:
    raw = _normalize_text(raw_text)
    page = _normalize_text(evidence)
    if not raw or not page:
        return False
    if raw in page:
        return True
    fragments = [
        _normalize_text(part)
        for part in re.split(r"[\n\r|•]+", str(raw_text or ""))
        if _normalize_text(part)
    ]
    if len(fragments) > 1 and all(fragment in page for fragment in fragments):
        return True
    stripped = _without_ui_actions(raw_text)
    return bool(stripped) and stripped in _without_ui_actions(evidence)


# 模型把相邻几行拼在一起、中间改了连接词时，用页面上涵盖这些片段的连续原文替换。
_MAX_RECOVER_LINES = 8


def recover_contiguous_quote(raw_text: str, evidence: str) -> str | None:
    """原文已是页面连续引用时原样返回；否则在很近的行距内找回页面自己的连续片段。"""
    if raw_text_supported(raw_text, evidence) and _normalize_text(raw_text) in _normalize_text(evidence):
        return str(raw_text)
    fragments = [_normalize_text(part) for part in re.split(r"[\n\r|•]+|(?<=[.!?])\s+", str(raw_text or "")) if _normalize_text(part)]
    if not fragments:
        return None
    def _on_line(fragment: str, line: str) -> bool:
        core = fragment.rstrip(" .")
        return bool(core) and (fragment in line or core in line or fragment in line.rstrip(" ."))

    lines = str(evidence or "").splitlines()
    normalized = [_normalize_text(line) for line in lines]
    starts = [index for index, line in enumerate(normalized) if fragments[0] and _on_line(fragments[0], line)]
    for start in starts:
        found = 0
        last = start
        for fragment in fragments:
            hit = next((index for index in range(last, min(len(lines), start + _MAX_RECOVER_LINES + 1))
                        if _on_line(fragment, normalized[index])), None)
            if hit is None:
                break
            last = hit
            found += 1
        if found == len(fragments) and last - start <= _MAX_RECOVER_LINES:
            recovered = "\n".join(lines[start:last + 1]).strip()
            if recovered and raw_text_supported(recovered, evidence):
                return recovered
    return str(raw_text) if raw_text_supported(raw_text, evidence) else None

