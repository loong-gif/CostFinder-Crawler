"""抓取页面归属哪家商家，以及促销内容取哪些文字。

页面是不是另一个城市的分店、一段文字是样板还是乱码、是否写了价格或折扣，由决策模型判断（utils/page_decisions.py）；
长度、空格、金额与百分号格式的检查是确定性的。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import NamedTuple, Sequence
from urllib.parse import urlparse

from utils.page_decisions import BOILERPLATE, GARBLED, OFFER_TEXT, is_other_branch_page, segment_kinds

SHARED_HOSTS = {"facebook.com", "zoca.com"}
# 金额、百分比与单价的书写格式
PRICE_FORMAT = re.compile(r"[$€£]\s?\d|\d+(?:\.\d+)?\s*%|\bper\s+unit\b|/\s?unit\b", re.IGNORECASE)
PROMOTION_SMASHED_WORD = re.compile(r"[a-z][A-Z]{2,}[a-zA-Z]*")


@dataclass(frozen=True)
class GateDecision:
    accepted: bool
    business_id: int | None
    reason: str


def _parse_url(url: str):
    value = str(url or "").strip()
    return urlparse(value if "://" in value else f"https://{value}")


def normalize_host(url: str) -> str:
    return (_parse_url(url).hostname or "").lower().removeprefix("www.")


def _identity_blob(source: dict) -> str:
    return " ".join(
        str(source.get(key) or "") for key in ("url", "title", "description", "text")
    ).casefold()


def _contains_phrase(text: str, phrase: str) -> bool:
    return bool(
        phrase
        and re.search(
            rf"(?<!\w){re.escape(phrase.casefold())}(?!\w)",
            text.casefold(),
        )
    )


def _normalize_words(value: str) -> str:
    return re.sub(
        r"[\W_]+",
        " ",
        str(value or "").casefold().replace("&", " and "),
    ).strip()


def _has_strong_identity(source: dict, business: dict) -> bool:
    blob = _identity_blob(source)
    city = str(business.get("city") or "").strip()
    address = _normalize_words(business.get("address", ""))
    return _contains_phrase(blob, city) or bool(
        address and _contains_phrase(_normalize_words(blob), address)
    )


def _has_business_name_identity(source: dict, business: dict) -> bool:
    name = _normalize_words(business.get("name", ""))
    blob = _normalize_words(_identity_blob(source))
    return bool(name and _contains_phrase(blob, name))


def resolve_business(
    source: dict,
    businesses: Sequence[dict],
    multilocation_hosts: set[str],
) -> GateDecision:
    host = normalize_host(source.get("url", ""))
    matches = [row for row in businesses if normalize_host(row.get("website", "")) == host]
    if len(matches) != 1:
        return GateDecision(False, None, "ambiguous_host" if matches else "unmatched_host")
    business = matches[0]
    if host in multilocation_hosts and is_other_branch_page(source, business):
        return GateDecision(False, None, "multilocation_without_target_identity")
    has_identity = _has_strong_identity(source, business)
    if host in SHARED_HOSTS and not has_identity:
        return GateDecision(False, None, "ambiguous_host")
    if host in SHARED_HOSTS and not _has_business_name_identity(source, business):
        return GateDecision(False, None, "ambiguous_host")
    if host in multilocation_hosts and not has_identity:
        return GateDecision(False, None, "multilocation_without_target_identity")
    return GateDecision(True, int(business["business_id"]), "matched")


def _normalize_compare_text(text: str) -> str:
    value = str(text or "").replace("\u2013", "-").replace("\u2014", "-")
    return re.sub(r"\s+", " ", value).strip()


def validate_service(
    item: dict,
    evidence: str,
    *,
    source_url: str = "",
) -> GateDecision:
    from utils.service_price_guard import normalize_service_catalog_item

    decision = normalize_service_catalog_item(
        item,
        source_url=source_url,
        evidence=evidence,
    )
    if not decision.accepted:
        return GateDecision(False, None, decision.reason)
    return GateDecision(True, None, "validated")


def validate_membership(item: dict, evidence: str) -> GateDecision:
    from utils.membership_evidence import prepare_membership_write
    decision = prepare_membership_write(item, evidence)
    return GateDecision(decision["accepted"], None, decision["reason"])


def _promotion_content_title_only(segments: Sequence[str], title: str) -> bool:
    if len(segments) != 1:
        return False
    return (
        _normalize_compare_text(segments[0]).casefold()
        == _normalize_compare_text(title).casefold()
    )


def _markdown_section_bounds(lines: list[str], title_idx: int) -> tuple[int, int]:
    header_level = 1
    for i in range(title_idx, -1, -1):
        match = re.match(r"^(#{1,3})\s", lines[i].strip())
        if match:
            header_level = len(match.group(1))
            section_start = i + 1
            break
    else:
        section_start = 0
    section_end = len(lines)
    for i in range(title_idx + 1, len(lines)):
        match = re.match(r"^(#{1,3})\s", lines[i].strip())
        if match and len(match.group(1)) <= header_level:
            section_end = i
            break
    return section_start, section_end


def _line_to_promotion_segment(line: str) -> str:
    stripped = line.strip()
    if not stripped:
        return ""
    alt = re.match(r"!\[(.*?)\]", stripped)
    if alt:
        return alt.group(1).strip().replace("%20", " ")
    return re.sub(r"^[-*]\s*", "", stripped).strip()


class Judged(NamedTuple):
    kind: str  # page_decisions.SEGMENT_KINDS 的键；结构检查已不合格的文字为空串
    low_quality: bool
    signal: bool  # 写了价格或折扣


def _judge(texts: Sequence[str]) -> dict[str, Judged]:
    """每段文字（按 _normalize_compare_text 规范化）的判断；同一页面的文字一起问决策模型。
    单词粘连、过长无空格的文字是结构问题，不再问模型；短文字只有写了价格或折扣才合格。"""
    unique = list(dict.fromkeys(text for text in (_normalize_compare_text(t) for t in texts) if text))
    broken = {text for text in unique if PROMOTION_SMASHED_WORD.search(text) or (len(text) > 18 and " " not in text)}
    asked = [text for text in unique if text not in broken]
    kinds = dict(zip(asked, segment_kinds(asked)))
    judged: dict[str, Judged] = {}
    for text in unique:
        kind = kinds.get(text, "")
        signal = bool(PRICE_FORMAT.search(text)) or kind == OFFER_TEXT
        short = (len(text) < 10 or (len(text.split()) == 1 and len(text) < 20)) and not signal
        judged[text] = Judged(kind, text in broken or kind in (BOILERPLATE, GARBLED) or short, signal)
    return judged


def _verdict(judged: dict[str, Judged], segment: str) -> Judged:
    return judged.get(_normalize_compare_text(segment), Judged("", True, False))


def _mostly_low_quality(segments: Sequence[str]) -> bool:
    if not segments:
        return True
    judged = _judge(segments)
    bad = sum(1 for segment in segments if _verdict(judged, segment).low_quality)
    return bad / len(segments) >= 0.5


def _dedupe_segments(segments: Sequence[str]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for segment in segments:
        text = _normalize_compare_text(segment)
        if not text:
            continue
        key = text.casefold()
        if key in seen:
            continue
        seen.add(key)
        out.append(text)
    return out


def _segment_supported_by_evidence(segment: str, evidence: str) -> bool:
    norm = _normalize_compare_text(segment)
    evidence_cf = evidence.casefold()
    if norm.casefold() in evidence_cf:
        return True
    words = [word for word in re.findall(r"\w+", norm) if len(word) > 2]
    if not words:
        return False
    hits = sum(1 for word in words if word.casefold() in evidence_cf)
    return hits >= max(1, len(words) // 2)


def filter_promotion_segments(segments: Sequence[str], evidence: str) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    judged = _judge(segments)
    for segment in segments:
        text = _normalize_compare_text(segment)
        if not text or judged[text].low_quality:
            continue
        if len(text) > 12 and not _segment_supported_by_evidence(text, evidence):
            continue
        key = text.casefold()
        if key in seen:
            continue
        seen.add(key)
        out.append(text)
    return out


def extract_promotion_content_from_markdown(evidence: str) -> list[str]:
    """Promotion lines from markdown image alt text, headings, sentences and lines. Alt text and headings count
    when they are readable offer text; sentences when they state a price or discount; lines when they carry a
    price or discount. The page's candidates go to the decision model in one request."""
    texts = _markdown_candidates(evidence)
    judged = _judge([text for _, text in texts])
    segments: list[str] = []
    seen: set[str] = set()
    for role, text in texts:
        if not text or text.casefold() in seen:
            continue
        verdict = judged[text]
        wanted = {"label": True, "sentence": verdict.kind == OFFER_TEXT, "line": verdict.signal}[role]
        if wanted and not verdict.low_quality:
            seen.add(text.casefold())
            segments.append(text)
    return segments


def _markdown_candidates(evidence: str) -> list[tuple[str, str]]:
    """markdown 中可作促销内容的（角色，规范化文字）：图片 alt 与标题为 label，长句为 sentence，整行为 line。"""
    candidates: list[tuple[str, str]] = []
    for match in re.finditer(r"!\[([^\]]+)\]\(", evidence):
        candidates.append(("label", match.group(1)))
    for line in str(evidence or "").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("!["):
            continue
        heading = re.match(r"^#{1,3}\s+(.*)$", stripped)
        if heading:
            candidates.append(("label", heading.group(1)))
            continue
        candidates += [("sentence", s) for s in re.split(r"(?<=[.?!])\s+", stripped) if len(s) >= 25]
        candidates.append(("line", _line_to_promotion_segment(stripped)))
    return [(role, _normalize_compare_text(str(raw or "").replace("%20", " "))) for role, raw in candidates]


def promotion_evidence_markdown(scrape: dict) -> str:
    """Prefer readable markdown over OCR when the page already has alt/FAQ signals."""
    markdown = str(scrape.get("markdown") or "")
    if extract_promotion_content_from_markdown(markdown):
        return markdown
    ocr = str(scrape.get("markdown_ocr") or "").strip()
    return ocr or markdown


def build_promotion_content(item: dict, evidence: str) -> list[str]:
    """Merge LLM segments with markdown extraction; drop OCR garbage on image-heavy pages."""
    llm_raw = [
        str(value).strip() for value in item.get("promotion_content") or [] if str(value).strip()
    ]
    # 本页的全部文字一次交给决策模型，之后各步骤读缓存
    _judge(llm_raw + [text for _, text in _markdown_candidates(evidence)])
    from_markdown = extract_promotion_content_from_markdown(evidence)
    llm_filtered = filter_promotion_segments(llm_raw, evidence)

    if _mostly_low_quality(llm_raw) and from_markdown:
        merged = from_markdown
    elif len(llm_filtered) >= 2:
        merged = _dedupe_segments(llm_filtered + from_markdown)
    elif from_markdown:
        merged = from_markdown
    else:
        merged = filter_promotion_segments(expand_promotion_content(item, evidence), evidence)

    title = _normalize_compare_text(item.get("promotion_title") or "")
    if title:
        merged = [
            segment
            for segment in merged
            if _normalize_compare_text(segment).casefold() != title.casefold()
        ]
    return merged or from_markdown or llm_filtered


def expand_promotion_content(item: dict, evidence: str) -> list[str]:
    """ponytail: when LLM returns title-only content, pull same-section markdown lines."""
    title = str(item.get("promotion_title") or "").strip()
    segments = [str(value).strip() for value in item.get("promotion_content") or [] if str(value).strip()]
    if len(segments) > 1 or (len(segments) == 1 and not _promotion_content_title_only(segments, title)):
        return filter_promotion_segments(segments, evidence) or segments

    lines = str(evidence or "").splitlines()
    title_norm = _normalize_compare_text(title).casefold()
    title_idx = next(
        (
            index
            for index, line in enumerate(lines)
            if title_norm in _normalize_compare_text(line).casefold()
        ),
        None,
    )
    if title_idx is None:
        return segments

    section_start, section_end = _markdown_section_bounds(lines, title_idx)
    section = [segment for segment in (_line_to_promotion_segment(line) for line in lines[section_start:section_end])
               if segment]
    judged = _judge(section)
    expanded: list[str] = []
    seen: set[str] = set()
    for segment in section:
        verdict = _verdict(judged, segment)
        if verdict.kind == BOILERPLATE:
            continue
        segment_norm = _normalize_compare_text(segment).casefold()
        if segment_norm in seen:
            continue
        if verdict.signal or title_norm in segment_norm:
            seen.add(segment_norm)
            expanded.append(segment)

    if _promotion_content_title_only(expanded or segments, title):
        for line in lines[title_idx + 1 : min(title_idx + 8, section_end)]:
            segment = _line_to_promotion_segment(line)
            if not segment or segment.startswith("http") or _verdict(judged, segment).kind == BOILERPLATE:
                continue
            segment_norm = _normalize_compare_text(segment).casefold()
            if segment_norm in seen or len(segment) < 12:
                continue
            seen.add(segment_norm)
            expanded.append(segment)

    if not expanded:
        return filter_promotion_segments(segments, evidence) or segments
    merged: list[str] = []
    seen = set()
    for segment in segments + expanded:
        key = _normalize_compare_text(segment).casefold()
        if key in seen:
            continue
        seen.add(key)
        merged.append(segment)
    return filter_promotion_segments(merged, evidence) or merged


def validate_promotion(item: dict, evidence: str) -> GateDecision:
    title = str(item.get("promotion_title") or "").strip()
    if not title:
        return GateDecision(False, None, "missing_promotion_title")
    segments = [
        str(value).strip() for value in item.get("promotion_content") or [] if str(value).strip()
    ]
    if not segments:
        return GateDecision(False, None, "missing_promotion_content")
    if _mostly_low_quality(segments):
        return GateDecision(False, None, "low_quality_promotion_content")
    judged = _judge(segments)
    if not any(_verdict(judged, segment).signal for segment in segments):
        return GateDecision(False, None, "promotion_content_missing_price_signal")
    return GateDecision(True, None, "validated")
