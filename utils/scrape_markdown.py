from __future__ import annotations

import os
import re

from utils.price_decisions import boilerplate

DEFAULT_SCRAPE_MARKDOWN_MAX_CHARS = int(os.getenv("FIRECRAWL_SCRAPE_MAX_MARKDOWN_CHARS", "120000"))

_SKIP_LINE_PREFIXES = (
    "[skip to content]",
    "[call now button]",
)

_TRAILING_CUT_MARKERS = (
    "\ngrowth99",
    "\n![lou lou medspa]",
    "\nbook an appointment",
    "\nany questions?",
)


def _normalize_blank_lines(text: str) -> str:
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


# 正文的一级标题：ATX「# 标题」，或 setext（一行文字紧跟一行三个以上的 =）。标题之前是导航、通知卡片等页头区域
_PAGE_TITLE = re.compile(r"(?m)^(?:#\s+\S|[^\s=#][^\n]*\n={3,}[ \t]*$)")


def _trim_leading_chrome(text: str) -> str:
    match = _PAGE_TITLE.search(text)
    if not match or match.start() == 0:
        return text
    prefix = text[: match.start()]
    if (
        "[skip to content]" in prefix.lower()
        or prefix.count("](") >= 2
        or len(prefix.strip()) < 800
    ):
        return text[match.start() :].lstrip()
    return text


_BANNER_PROMO = re.compile(r"\d+(?:\.\d+)?\s*%\s*off\b|\$\s?\d[\d,]*(?:\.\d+)?\s*off\b|\bsave\s+(?:up\s+to\s+)?\$?\d",
                           re.IGNORECASE)
_HEADING_LINE = re.compile(r"^\s*#{1,6}\s+(\S.*)$")


def banner_offer_line(line: str) -> bool:
    """横幅里写明折扣的那一行（% off、$ off、save $）。"""
    return bool(_BANNER_PROMO.search(line))


def site_banner_blocks(raw_markdown: str) -> list[str]:
    """正文第一个一级标题之前（导航、通知卡片等页头区域）带折扣措辞的横幅块：以小标题开头，到下一个标题为止，
    原样保留其中的文字与条款链接；同一横幅重复出现时只保留一次。促销中心页用它补回被 _trim_leading_chrome 删掉的全站横幅。"""
    match = _PAGE_TITLE.search(raw_markdown)
    prefix = raw_markdown[: match.start()] if match else ""
    blocks: list[str] = []
    seen: set[str] = set()
    heading, lines = None, []

    def flush() -> None:
        body = [line for line in lines if line]
        if heading and any(banner_offer_line(line) for line in body):
            key = re.sub(r"[^0-9a-z%$]+", "", " ".join([heading, *body]).casefold())
            if key not in seen:
                seen.add(key)
                blocks.append("\n\n".join([f"### {heading}", *body]))

    for raw in prefix.splitlines():
        found = _HEADING_LINE.match(raw)
        if found:
            flush()
            heading, lines = found.group(1).strip(), []
            continue
        line = raw.strip()
        # 卡片里的图片不是文字内容；列表符号属于导航结构
        if heading is not None and not line.startswith(("![", "* ![", "+ ![")):
            lines.append(line.lstrip("*+ ").strip() if line[:2] in ("* ", "+ ") else line)
    flush()
    return blocks


def _cut_trailing_widget_blocks(text: str) -> str:
    lower = text.lower()
    cut_at = len(text)
    for marker in _TRAILING_CUT_MARKERS:
        idx = lower.find(marker)
        if idx >= 0:
            cut_at = min(cut_at, idx)
    if cut_at < len(text):
        return text[:cut_at].rstrip()
    return text


def _section_entry(part: str) -> tuple[str, str]:
    heading, _, body = part.lstrip("#").strip().partition("\n")
    return heading.strip(), " ".join(body.split())[:300]


def _drop_noise_sections(text: str) -> str:
    parts = re.split(r"(?m)(?=^#{1,6}\s+)", text)
    if len(parts) <= 1:
        return text
    sections = [part for part in parts if part.strip()]
    # 段落正文后面可能接着表单等小组件：整段像模板文字时，去掉小组件后仍是正文的部分照常保留
    trimmed = {part: _cut_trailing_widget_blocks(part) for part in sections if part.startswith("#")}
    asked = list(dict.fromkeys(text for pair in trimmed.items() for text in pair))
    # 各小标题连同段落开头一次请求判断是否是网站模板文字（表单、cookie、订阅、页脚、调试输出等）
    noise = dict(zip(asked, boilerplate([_section_entry(text) for text in asked])))
    kept = []
    for part in sections:
        if not noise.get(part):
            kept.append(part)
        elif not noise[trimmed[part]] and _section_entry(trimmed[part])[1]:
            kept.append(trimmed[part] + "\n\n")
    return _normalize_blank_lines("".join(kept))


def _drop_skip_lines(text: str) -> str:
    lines: list[str] = []
    for line in text.splitlines():
        stripped = line.strip().lower()
        if any(stripped.startswith(prefix) for prefix in _SKIP_LINE_PREFIXES):
            continue
        lines.append(line)
    return "\n".join(lines)


def denoise_scrape_markdown(text: str) -> str:
    """Remove common widget/footer noise while keeping pricing/membership body."""
    raw = str(text or "").replace("\xa0", " ").strip()
    if not raw:
        return ""
    out = _drop_skip_lines(raw)
    out = _trim_leading_chrome(out)
    out = _drop_noise_sections(out)
    out = _cut_trailing_widget_blocks(out)
    return _normalize_blank_lines(out)


def truncate_scrape_markdown(text: str, *, max_chars: int | None = None) -> str:
    limit = max_chars if max_chars is not None else DEFAULT_SCRAPE_MARKDOWN_MAX_CHARS
    if limit <= 0 or len(text) <= limit:
        return text
    clipped = text[:limit].rstrip()
    if "\n" in clipped:
        clipped = clipped.rsplit("\n", 1)[0].rstrip()
    return clipped + "\n\n<!-- ponytail: markdown truncated -->"


def prepare_scrape_markdown(text: str, *, max_chars: int | None = None) -> str:
    return truncate_scrape_markdown(denoise_scrape_markdown(text), max_chars=max_chars)


if __name__ == "__main__":
    sample = (
        "[Skip to content](https://example.com/#content)\n\n"
        "# Membership\n\n### The Works $295/month\n\n"
        "**PLUS** choose ONE complimentary treatment per month.\n\n"
        "Growth99+\n\nUnable to submit form\n\n"
        "## Tracking Debug\n\n1. Source URL\n\nN/A\n\n"
        "BOOK AN APPOINTMENT\n\n[Call Now Button](tel:123)"
    )
    cleaned = prepare_scrape_markdown(sample, max_chars=500)
    assert "Membership" in cleaned and "295" in cleaned
    assert "Growth99" not in cleaned and "Tracking Debug" not in cleaned
    assert "Call Now Button" not in cleaned
