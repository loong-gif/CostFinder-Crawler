# 按 1440px 宽、静止状态，从原始 HTML 和抓取的样式表解析与隐藏相关属性的层叠。
# 样式表、选择器、条件或 JavaScript 内容使可见性无法判定时，assess_page 返回 needs_browser=True，由浏览器渲染裁决。
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from typing import Dict, Iterable, List, Mapping, Optional, Set, Tuple

from bs4 import NavigableString

from utils.crawler_visibility_cascade import Cascade
from utils.crawler_visibility_rules import (
    CONDITION_UNDECIDABLE, SELECTOR_UNDECIDABLE, STYLESHEET_UNAVAILABLE, RuleCollector,
)
from utils.crawler_visibility_sheets import Stylesheet, parse_document
from utils.crawler_visibility_values import VALUE_UNDECIDABLE, Box, compute_boxes
from utils.price_decisions import SITE_GRAPHIC, image_kinds

DESKTOP_WIDTH = 1440
# 轮播组件在加载时由 JavaScript 重排、克隆和隐藏幻灯片，层叠计算回答不了它们的静止状态
JS_WIDGET_CLASS = re.compile(r"(?:^|[-_])(?:swiper|slick|carousel|splide|flickity|glide|owl)(?:$|[-_])", re.I)
# 滚动动画库在加载后由 JavaScript 先隐藏、进入视口时再显示内容
ANIMATION_ATTRIBUTES = frozenset({"data-aos", "data-animation", "data-animate", "data-sal", "data-wow-delay"})
ANIMATION_CLASSES = frozenset({"wow", "animate__animated"})
EMBEDDED_TAGS = ("iframe", "object", "embed", "canvas")
CSS_UNCERTAIN_REASONS = frozenset({STYLESHEET_UNAVAILABLE, SELECTOR_UNDECIDABLE, CONDITION_UNDECIDABLE,
                                   VALUE_UNDECIDABLE})
MIN_VISIBLE_CHARS = 200
# 抓取正文里带价格的行：每一行的数字都必须出现在 CSS 判定可见的文字里，否则改用浏览器渲染核验
PRICE_LINE_RE = re.compile(
    r"(?:\$\s*\d[\d,]*(?:\.\d{1,2})?|\b\d[\d,]*(?:\.\d{1,2})?\s*%|"
    r"\b\d[\d,]*(?:\.\d{1,2})?\s*(?:usd|per\s+unit|/\s*unit|units?|syringes?|areas?|sessions?))",
    re.IGNORECASE,
)
PRICE_CONTEXT_RE = re.compile(
    r"\b(?:price|pricing|special|promotion|offer|discount|sale|regular|original|"
    r"membership|package|unit|syringe|area|session|save|free\s+units?)\b",
    re.IGNORECASE,
)


def price_lines(markdown: str) -> Tuple[str, ...]:
    """正文里带价格的行（小写、空白归一），排序去重。"""
    lines: Set[str] = set()
    for raw_line in str(markdown or "").splitlines():
        line = re.sub(r"\s+", " ", raw_line).strip().lower()
        if line and PRICE_LINE_RE.search(line) and PRICE_CONTEXT_RE.search(line):
            lines.add(line)
    return tuple(sorted(lines))


@dataclass(frozen=True)
class PageAssessment:
    needs_browser: bool
    reasons: Tuple[str, ...]
    visible_text: str
    visible_digest: str


def _visible_text(soup, boxes: Dict[int, Box]) -> str:
    chunks: List[str] = []
    for node in soup.descendants:
        if type(node) is not NavigableString or not node.strip():
            continue
        box = boxes.get(id(node.parent))
        if box and not (box.hidden or box.text_hidden or box.textless or box.details_closed):
            chunks.append(str(node))
    return re.sub(r"\s+", " ", " ".join(chunks)).strip()


def _image_hint(element) -> Tuple[str, str, str]:
    """图片的 (alt, 网址, title)；内嵌 data: 网址不含文件名，不作依据。"""
    srcset = str(element.get("srcset", "")).strip()
    url = str(element.get("src", "")).strip() or (srcset.split(",")[0].split()[0] if srcset else "")
    url = "" if url.startswith("data:") else url
    return str(element.get("alt", "")).strip(), url, str(element.get("title", "")).strip()


def _markup_reasons(elements: List, boxes: Dict[int, Box], classify_images: bool,
                    visibility_keyframes: bool) -> Set[str]:
    reasons: Set[str] = set()
    hints = []
    # 页面发现只判定可见文字；监控还要检查用途未能确认的图片。
    for element in elements:
        box = boxes[id(element)]
        if classify_images and element.name == "source" and element.parent.name == "picture":
            image = element.find_next_sibling("img")
            if image is not None:
                image_box = boxes[id(image)]
                if not image_box.hidden and image_box.values["visibility"] not in ("hidden", "collapse"):
                    hints.append(_image_hint(element))
        if box.hidden:
            continue
        if classify_images and element.name == "img":
            if box.values["visibility"] not in ("hidden", "collapse"):
                hints.append(_image_hint(element))
            elif visibility_keyframes:
                # shortcut: 不匹配动画名称，有可见性关键帧即复核隐藏图片；误触发复核增多时再细化。
                reasons.add("css_image_visibility_animation")
        if element.name in EMBEDDED_TAGS:
            reasons.add("embedded_content")
        classes = element.get("class", [])
        if any(JS_WIDGET_CLASS.search(name) for name in classes):
            reasons.add("js_widget_state")
        animated = any(str(element.get(name, "none")).strip().lower() not in ("none", "") for name in ANIMATION_ATTRIBUTES)
        if animated or ANIMATION_CLASSES & set(classes):
            reasons.add("js_animation")
    if any(not any(hint) for hint in hints) or any(kind != SITE_GRAPHIC for kind in image_kinds(hints)):
        reasons.add("image_promo_candidate")
    return reasons


def _numeric_tokens(fact: str) -> List[str]:
    return re.findall(r"\d+(?:[.,]\d+)*", str(fact))


def assess_page(markdown: str, raw_html: Optional[str], facts: Iterable[str] = (), *, page_url: str,
                stylesheets: Mapping[str, Stylesheet], width: float = DESKTOP_WIDTH,
                classify_images: bool = True) -> PageAssessment:
    """Decide whether crawler evidence is enough or the page must go to the browser.

    ``stylesheets`` is the result of ``utils.crawler_visibility_fetch.fetch_stylesheets``.
    """
    reasons: Set[str] = set()
    if not (markdown or "").strip():
        reasons.add("empty_markdown")
    if not (raw_html or "").strip():
        reasons.add("no_html")
        return PageAssessment(True, tuple(sorted(reasons)), "", "")
    soup = parse_document(raw_html)
    collector = RuleCollector(stylesheets, width)
    cascade = Cascade(soup, collector.collect(soup, page_url))
    boxes, value_reasons = compute_boxes(cascade)
    text = _visible_text(soup, boxes)
    reasons |= (collector.reasons | cascade.reasons | value_reasons
                | _markup_reasons(cascade.index.elements, boxes, classify_images, collector.visibility_keyframes)
                | _text_reasons(text, len(soup.find_all("script")), facts))
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest() if text else ""
    return PageAssessment(bool(reasons), tuple(sorted(reasons)), text, digest)


def _text_reasons(text: str, scripts: int, facts: Iterable[str]) -> Set[str]:
    reasons: Set[str] = set()
    if len(text) < MIN_VISIBLE_CHARS:
        reasons.add("thin_visible_text")
    if scripts >= 8 and len(text) < 2000:
        reasons.add("script_heavy_page")
    lowered = text.casefold()
    if any((tokens := _numeric_tokens(fact)) and not all(token in lowered for token in tokens) for fact in facts):
        reasons.add("claim_not_in_visible_text")
    return reasons
