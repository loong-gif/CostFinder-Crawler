"""Deterministic evidence rules for the ``clinic_services`` repair job."""
from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Iterable

from utils.price_decisions import REGULAR, price_roles

CANONICAL_SERVICES = (
    "Botox", "Dysport", "Daxxify", "Xeomin", "Jeuveau", "Letybo",
    "Dermal Filler", "Juvéderm", "Radiesse", "Sculptra",
)
_PATTERNS = {
    "Botox": r"\bbotox\b", "Dysport": r"\bdysport\b", "Daxxify": r"\bdaxxify\b",
    "Xeomin": r"\bxeomin\b", "Jeuveau": r"\bjeuveau\b", "Letybo": r"\bletybo\b",
    "Dermal Filler": r"\b(?:dermal\s+)?fillers?\b", "Juvéderm": r"\bjuv[ée]derm\b",
    "Radiesse": r"\bradiesse\b", "Sculptra": r"\bsculptra\b",
}
_UNITS = {
    "unit": r"(?:per|/)\s*units?\b", "syringe": r"(?:per|/)\s*syringe\b",
    "vial": r"(?:per|/)\s*vial\b", "treatment": r"(?:per|/)\s*treatment\b",
    "session": r"(?:per|/)\s*session\b", "area": r"(?:per|/)\s*area\b",
    "shot": r"(?:per|/)\s*shot\b",
}
_PRICE = re.compile(r"\$\s*(\d+(?:\.\d{1,2})?)\b")


@dataclass(frozen=True)
class EvidenceDecision:
    regular_price: Decimal | None
    unit_type: str | None
    raw_text: str
    verified: bool
    reason: str


def service_category(service_name: str) -> str:
    return "Neurotoxin" if service_name in CANONICAL_SERVICES[:6] else "Filler"


def service_mentions(text: str) -> list[str]:
    return [name for name, pattern in _PATTERNS.items() if re.search(pattern, text, re.I)]


def _lines(text: str) -> Iterable[str]:
    for value in re.split(r"[\r\n]+", text or ""):
        line = re.sub(r"\s+", " ", value).strip()
        if line:
            yield line


def _unit(line: str) -> str | None:
    for unit, pattern in _UNITS.items():
        if re.search(pattern, line, re.I):
            return unit
    return None


def evaluate_service(service_name: str, evidence_texts: Iterable[str]) -> EvidenceDecision:
    """Return the first explicit non-promotional catalogue price, if any.

    A price line must name exactly one target service; this prevents a Botox
    record from borrowing Dysport's amount in a shared pricing list.
    """
    lines = [line for text in evidence_texts for line in _lines(str(text or "")) if service_name in service_mentions(line)]
    priced = [(line, prices[0]) for line in lines
              if len(service_mentions(line)) == 1 and len(prices := _PRICE.findall(line)) == 1 and _unit(line)]
    roles = price_roles([(line, amount, None) for line, amount in priced])
    for (line, amount), role in zip(priced, roles):
        if role == REGULAR:
            return EvidenceDecision(Decimal(amount), _unit(line), line, True, "priced_evidence")
    fallback = lines[0] if lines else ""
    if fallback:
        return EvidenceDecision(None, _unit(fallback), fallback, True, "service_existence_evidence")
    return EvidenceDecision(None, None, "", False, "missing_service_evidence")
