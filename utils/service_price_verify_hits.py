from __future__ import annotations

import re
from dataclasses import dataclass, field, replace
from decimal import Decimal, InvalidOperation
from typing import Any, Optional

from utils.price_decisions import (
    DEAL_ROLES,
    FROM_OR_PACKAGE,
    MARKET_AVERAGE,
    NOT_PRICE,
    REGULAR,
    holds,
    page_about_service_question,
    price_roles,
)

# service_name -> alias regexes (first match wins among candidate lines)
SERVICE_ALIASES: dict[str, list[str]] = {
    "Botox": [r"\bbotox\b", r"\bbotulinum\b"],
    "Dysport": [r"\bdysport\b"],
    "Daxxify": [r"\bdaxxify\b"],
    "Xeomin": [r"\bxeomin\b"],
    "Jeuveau": [r"\bjeuveau\b", r"\bnewtox\b"],
    "Letybo": [r"\bletybo\b"],
    "Juvéderm": [r"\bjuv[eé]derm\b", r"\bjuvederm\b"],
    "Sculptra": [r"\bsculptra\b"],
    "Radiesse": [r"\bradiesse\b"],
    "Dermal Filler": [
        r"\bdermal\s*fillers?\b",
        r"\bfillers?\b",
        r"\brestylane\b",
        r"\bversa\b",
        r"\brevanesse\b",
    ],
}

FROM_RE = re.compile(r"\bfrom\b", re.I)
UNIT_HINT_RE = re.compile(
    r"\b(per\s+)?(unit|syringe|vial|area|treatment|session|ml|mg)\b", re.I
)
# Require $ or USD — bare integers like "1/2 syringe" must not count as prices.
PRICE_RE = re.compile(
    r"(?:USD\s*)?\$\s*(\d{1,3}(?:,\d{3})*(?:\.\d{1,2})?)\s*"
    r"(?:/\s*|\s+per\s+)?(unit|syringe|vial|area|treatment|session|ml|mg)?",
    re.I,
)
RANGE_RE = re.compile(
    r"\$\s*(\d+(?:\.\d+)?)\s*[-–—to]+\s*\$?\s*(\d+(?:\.\d+)?)", re.I
)


@dataclass
class PriceHit:
    amount: Decimal
    line_idx: int
    line: str
    is_from: bool
    has_unit: bool
    is_range: bool
    # 价格行周围的文字（价格行本身没有写服务名时）与决策模型判断的价格角色（utils/price_decisions.PRICE_ROLES）
    context: str = ""
    role: str = ""

    @property
    def is_promo(self) -> bool:
        return self.role in DEAL_ROLES

    @property
    def starting_price(self) -> bool:
        return self.is_from or self.role == FROM_OR_PACKAGE


@dataclass
class ExtractResult:
    proposed_price: Optional[Decimal]
    evidence: str
    verdict_hint: str  # regular | promo_only | not_found
    needs_review: bool
    notes: list[str] = field(default_factory=list)


def parse_decimal(val: Any) -> Optional[Decimal]:
    if val is None or val == "":
        return None
    try:
        return Decimal(str(val).replace(",", "").strip())
    except (InvalidOperation, ValueError):
        return None


def prices_equal(a: Optional[Decimal], b: Optional[Decimal]) -> bool:
    if a is None or b is None:
        return False
    return a.quantize(Decimal("0.01")) == b.quantize(Decimal("0.01"))


def service_alias_res(service_name: str) -> list[re.Pattern[str]]:
    pats = SERVICE_ALIASES.get(service_name, [re.escape(service_name)])
    return [re.compile(p, re.I) for p in pats]


def line_matches_service(line: str, service_name: str) -> bool:
    low = line.lower()
    # Avoid cross-talk: Botox line shouldn't match when looking for Dermal Filler via "filler"
    # if a more specific brand is named on the same line alone — still OK for Dermal Filler.
    for rx in service_alias_res(service_name):
        if rx.search(line):
            # For generic filler aliases, require service_name == Dermal Filler (caller ensures).
            if service_name == "Dermal Filler" and rx.pattern in (r"\bfillers?\b",):
                # Skip lines that are clearly a named brand already covered elsewhere
                if re.search(
                    r"\b(juv[eé]derm|juvederm|sculptra|radiesse|restylane|versa|revanesse)\b",
                    low,
                ):
                    # Still allow if "dermal filler" framing + brand — keep if filler word present
                    if "dermal" not in low and "filler" in low:
                        return True
                    return True
            return True
    return False


def parse_price_hits_on_line(line: str, line_idx: int, context: str = "") -> list[PriceHit]:
    """行内的价格（区间取下限）；价格角色由 with_roles 判断。"""
    hits: list[PriceHit] = []
    for m in RANGE_RE.finditer(line):
        a, b = parse_decimal(m.group(1)), parse_decimal(m.group(2))
        if a is None or b is None:
            continue
        hits.append(PriceHit(amount=a, line_idx=line_idx, line=line.strip(), is_from=True,
                             has_unit=bool(UNIT_HINT_RE.search(line)), is_range=True, context=context))
    if hits:
        return hits
    for m in PRICE_RE.finditer(line):
        amt = parse_decimal(m.group(1))
        if amt is None or amt <= 0:
            continue
        unit = (m.group(2) or "").lower()
        has_unit = bool(unit) or bool(UNIT_HINT_RE.search(line))
        hits.append(PriceHit(amount=amt, line_idx=line_idx, line=line.strip(), is_from=bool(FROM_RE.search(line)),
                             has_unit=has_unit, is_range=False, context=context))
    return hits


def with_roles(hits: list[PriceHit]) -> list[PriceHit]:
    """一次请求判断全部价格的角色；去掉市场均价与不是价格的命中。"""
    roles = price_roles([(h.line, h.amount, h.context or None) for h in hits])
    return [replace(h, role=role) for h, role in zip(hits, roles) if role not in (MARKET_AVERAGE, NOT_PRICE)]


def extract_hits_from_line(line: str, line_idx: int, service_name: str) -> list[PriceHit]:
    if not line_matches_service(line, service_name):
        return []
    return parse_price_hits_on_line(line, line_idx)


def page_implies_service(url: str, lines: list[str], service_name: str) -> bool:
    """页面（URL 与开头的行）是否以这个服务为主。"""
    return holds([page_about_service_question(url, [line for line in lines[:25] if line], service_name)])[0]


def score_hit(h: PriceHit) -> tuple:
    """Higher is better for regular-price selection."""
    return (
        0 if h.is_promo else 1,
        1 if h.role == REGULAR else 0,
        0 if h.starting_price else 1,
        1 if h.has_unit else 0,
        0 if h.is_range else 1,
        # prefer typical tox unit prices over huge package totals when unit present
        float(h.amount) if h.amount < 200 else -float(h.amount),
    )
