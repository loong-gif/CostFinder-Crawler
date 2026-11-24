from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from difflib import SequenceMatcher
from typing import Any, Mapping

from utils.decision_questions import CONDITION, chosen, only_customer_flag, sentence_role_question
from utils.render_review import claim_anchors

# 条款段落开头的「标题 + 脚注符号」前缀（例如「Botox New Patient Promotion ‡‡Valid on ...」）
_TERMS_PREFIX = re.compile(r"^.*?[‡†¶§◊✢✴ⱽǂ^#*]+\s*(?=[A-Z])")
_SENTENCE_SPLIT = re.compile(r"(?<=[.!?])\s+(?=[A-Z(])")
QUOTE_SIMILARITY = 0.85
QUOTE_MIN_WORDS = 4
# 引用与页面不同的词里出现这些词时不算同一句：否定、限定与适用对象（"t" 来自 can't、don't 规范化后的残片）
QUOTE_FIXED_WORDS = frozenset("not no non never cannot t only except excluding excludes exclude without new first "
                              "existing returning member members all".split())
SECTION_LINES = 30


@dataclass(frozen=True)
class OfferEvidenceIssue:
    field: str
    reason: str
    value: Any

    def as_dict(self) -> dict[str, Any]:
        return {"field": self.field, "reason": self.reason, "value": self.value}


def _normalize_text(value: Any) -> str:
    # 商标符号在 NFKC 之前去掉（NFKC 会把 ™ 展开成 TM）；markdown 强调符 _ 与 * 不属于页面文字
    text = re.sub(r"[™®©_*]", "", str(value or ""))
    text = unicodedata.normalize("NFKC", text).casefold()
    text = text.replace("–", "-").replace("—", "-")
    text = re.sub(r"[^\w$%./+-]+", " ", text).strip()
    # 标点前的空白不属于页面文字（句号单独占一行时会产生）
    text = re.sub(r"\s+(?=[.,;:!?)])", "", text)
    return re.sub(r"\s*-\s*", "-", text)


def quote_supported(quote: Any, normalized_source: str) -> bool:
    """引用能在页面中找到：逐字出现，或与页面上一段文字字符相似度不低于 QUOTE_SIMILARITY
    （OCR 或抄写时改了冠词、代词、标点）。不同的词里有数字、金额、百分比或 QUOTE_FIXED_WORDS 时不算，
    这些词改了就是另一个事实。短于 QUOTE_MIN_WORDS 个词的引用必须逐字出现。"""
    words = _normalize_text(quote).split()
    if not words:
        return False
    if " ".join(words) in normalized_source:
        return True
    if len(words) < QUOTE_MIN_WORDS:
        return False
    page = normalized_source.split()
    starts = {word for word in words[:3]}
    for start in (index for index, word in enumerate(page) if word in starts):
        window = page[start:start + len(words) + 2]
        matcher = SequenceMatcher(None, words, window, autojunk=False)
        end = max((block.b + block.size for block in matcher.get_matching_blocks() if block.size), default=0)
        window = window[:end]
        if SequenceMatcher(None, " ".join(words), " ".join(window), autojunk=False).ratio() < QUOTE_SIMILARITY:
            continue
        changed = [word for tag, i1, i2, j1, j2 in SequenceMatcher(None, words, window, autojunk=False).get_opcodes()
                   if tag != "equal" for word in words[i1:i2] + window[j1:j2]]
        if not any(re.search(r"[\d$%]", word) or word in QUOTE_FIXED_WORDS for word in changed):
            return True
    return False


def section_context(offer_raw_text: Any, page_text: Any, page_title: Any = None) -> str | None:
    """offer 上方的页面标题与区块标题：页面标题加上 offer 所在行之前 SECTION_LINES 行里不带金额或百分比的行
    （带金额的行是列表里的其他 offer）。渲染文本没有标题层级，"First Time Specials" 这类区块标题只能按位置取。
    offer 原文在页面上找不到时只给页面标题。"""
    fragments = [_normalize_text(part) for part in re.split(r"[\n\r|•]+", str(offer_raw_text or ""))]
    first = next((fragment for fragment in fragments if fragment), "")
    lines = str(page_text or "").splitlines()
    normalized = [_normalize_text(line) for line in lines]
    index = next((i for i, line in enumerate(normalized)
                  if first and line and (first in line or " " in line and first.startswith(line + " "))), None)
    above = [] if index is None else [line.strip() for line in lines[max(0, index - SECTION_LINES):index]
                                      if line.strip() and not claim_anchors(line)]
    parts = [str(page_title).strip()] if page_title and str(page_title).strip() else []
    parts += above
    return "\n".join(parts) or None


def card_sentences(card: str, offer_raw_text: str) -> list[str]:
    """卡片按句拆分，去掉条款标题与脚注符号前缀，跳过 offer 原文所在的句子。"""
    raw_key = _normalize_text(offer_raw_text)
    sentences: list[str] = []
    for line in str(card or "").splitlines():
        for sentence in _SENTENCE_SPLIT.split(line.strip()):
            text = " ".join(_TERMS_PREFIX.sub("", sentence).split())
            if text and not (raw_key and raw_key in _normalize_text(text)) and text not in sentences:
                sentences.append(text)
    return sentences


def card_condition_questions(card: str, offer_raw_text: str) -> list[dict[str, Any]]:
    return [sentence_role_question(sentence, offer_raw_text) for sentence in card_sentences(card, offer_raw_text)]


def card_conditions(card: str, offer_raw_text: str) -> list[str]:
    """offer 所在卡片中的条件句（原文）：决策模型判断每句是不是这条 offer 的限制或要求（包括只写新客或会员的句子）。
    结果只取决于卡片原文，不随 LLM 抽取的回答变化。"""
    sentences = card_sentences(card, offer_raw_text)
    roles = chosen([sentence_role_question(sentence, offer_raw_text) for sentence in sentences])
    return [sentence for sentence, role in zip(sentences, roles) if role == CONDITION]


def sanitize_conditions(
    conditions: Any,
    source: str,
) -> tuple[list[str] | None, tuple[OfferEvidenceIssue, ...]]:
    """Validate source evidence and return only requirement strings.

    Extraction still supplies ``requirement`` + ``evidence`` objects so the
    evidence gate can reject unsupported claims.  Persistence deliberately
    keeps only the requirement text because the database column is ``text[]``.
    """
    if conditions is None:
        return None, (OfferEvidenceIssue("conditions", "missing_conditions", None),)
    if not isinstance(conditions, list):
        return None, (OfferEvidenceIssue("conditions", "must_be_array", conditions),)

    normalized_source = _normalize_text(source)
    output: list[str] = []
    seen: set[str] = set()
    issues: list[OfferEvidenceIssue] = []
    for index, raw in enumerate(conditions):
        field = f"conditions[{index}]"
        if not isinstance(raw, Mapping):
            issues.append(OfferEvidenceIssue(field, "must_be_object", raw))
            continue
        extra_fields = set(raw) - {"requirement", "evidence"}
        if extra_fields:
            issues.append(OfferEvidenceIssue(field, "unexpected_fields", sorted(extra_fields)))
            continue
        raw_requirement = raw.get("requirement")
        raw_evidence = raw.get("evidence")
        if not isinstance(raw_requirement, str):
            issues.append(OfferEvidenceIssue(f"{field}.requirement", "must_be_string", raw_requirement))
            continue
        if not isinstance(raw_evidence, str):
            issues.append(OfferEvidenceIssue(f"{field}.evidence", "must_be_string", raw_evidence))
            continue
        requirement = raw_requirement.strip()
        evidence = raw_evidence.strip()
        if not requirement:
            issues.append(OfferEvidenceIssue(f"{field}.requirement", "missing_requirement", raw.get("requirement")))
            continue
        if not evidence:
            issues.append(OfferEvidenceIssue(f"{field}.evidence", "missing_evidence", raw.get("evidence")))
            continue
        # 只写新客或会员限制的条件与布尔字段重复，直接丢弃该条件
        if only_customer_flag(requirement):
            continue
        if not normalized_source or not quote_supported(evidence, normalized_source):
            issues.append(OfferEvidenceIssue(f"{field}.evidence", "not_supported_by_source", evidence))
            continue
        key = _normalize_text(requirement)
        if key in seen:
            continue
        seen.add(key)
        output.append(requirement)
    return output, tuple(issues)
